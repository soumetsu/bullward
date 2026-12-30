<script setup>
import SpyComparison from './SpyComparison.vue'
// Prompt 96: the paper automation journal. Every run of the profile with its report card, the daily record with the
// after-close AI review, breakdowns, every trade with its excursions and a chart replay, open positions, why entries
// were skipped, problems, backtest drift and a two-run comparison. Read-only: nothing here changes a run or places an
// order. Each request is fenced to the run and session it was made for, so a slow answer never shows under another run.
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { requestJson } from '../api'
import { routeHref } from '../routes'
import { chartEngine } from '../chartPreference'
import {
  BREAKDOWNS, closedTrades, compareCards, exitLabel, fixed, mergeTrades, minutes, money, percent, realizedCurve, returnCurves, reviewNote, rMultiple,
  runState, sortTrades, tone,
} from '../performance'
import BullChart from './BullChart.vue'
import TradeReplay from './TradeReplay.vue'

const props = defineProps({ profile: { type: Object, required: true } })
const emit = defineEmits(['select'])
const MIN_CURVE = 5        // sessions (or exits) before a curve says more than the figures beside it
const MIN_RATIO = 5        // finished sessions before Sharpe and Sortino mean anything
const RUN_PAGE = 50        // runs per list page, and runs per by-id request, as the server allows
const runs = ref([])
const runsNext = ref(null)
const runsError = ref('')
const loadingRuns = ref(false)
const assetFilter = ref('all')
const ASSET_FILTERS = [
  ['all', 'All Assets'],
  ['equities', 'Equities & Options'],
  ['crypto', 'Crypto'],
  ['events', 'Events'],
  ['futures', 'Futures'],
  ['forex', 'Forex'],
  ['fixed_income', 'Fixed Income & Commodities'],
]
const maPerfItems = ref([])
const maPerfError = ref('')
let maPerfTicket = 0
const showEquities = computed(() => assetFilter.value === 'all' || assetFilter.value === 'equities')
const showMultiAsset = computed(() => assetFilter.value !== 'equities')
const maRouteFor = ac => routeHref(ac === 'fixed_income' ? 'fixed-income' : ac)

async function loadMultiAssetPerformance() {
  if (!props.profile?.id) return
  const pid = props.profile.id, filter = assetFilter.value, ticket = ++maPerfTicket
  try {
    const q = new URLSearchParams({ profile_id: pid })
    if (filter !== 'all' && filter !== 'equities') q.set('asset_class', filter)
    const data = await requestJson('/api/markets/performance?' + q)
    if (ticket !== maPerfTicket || pid !== props.profile?.id || filter !== assetFilter.value) return
    maPerfItems.value = data.items ?? []
    maPerfError.value = ''
  } catch (cause) {
    if (ticket === maPerfTicket) maPerfError.value = cause.message
  }
}
const selectedId = ref(new URLSearchParams(globalThis.location?.search ?? '').get('run') || '')
const detail = ref(null)
const known = shallowRef(new Map())   // every loaded trade of the selected run, by id (see mergeTrades)
const olderLoaded = ref(false)
const olderNext = ref(null)
const detailError = ref('')
const loadingDetail = ref(false)
const loadingOlder = ref(false)
const session = ref('')
const compareId = ref('')
const breakdownKey = ref('playbook')
const sortKey = ref('closed')
const sortDesc = ref(true)
const replay = ref(null)
const openDay = ref('')
let runTicket = 0, detailTicket = 0, olderTicket = 0, requestSeq = 0, timer = null
let listLoads = 0, listGeneration = 0, polling = false

const run = computed(() => detail.value?.run ?? null)
const card = computed(() => detail.value?.card ?? null)
const selectedRun = computed(() => runs.value.find(item => item.id === selectedId.value) ?? null)
const compareRun = computed(() => runs.value.find(item => item.id === compareId.value) ?? null)
const comparison = computed(() => selectedRun.value && compareRun.value ? compareCards(selectedRun.value.card, compareRun.value.card) : [])
const finals = computed(() => (detail.value?.days ?? []).filter(day => day.final))
const curves = computed(() => {
  const lines = returnCurves(detail.value?.days)
  return lines[0]?.points.length >= MIN_CURVE ? lines : []
})
const loaded = computed(() => closedTrades(known.value, (detail.value?.open_positions ?? []).map(item => item.id)))
const realized = computed(() => {
  if (finals.value.length) return []
  const lines = realizedCurve(loaded.value)
  return lines[0]?.points.length >= MIN_CURVE ? lines : []
})
const trades = computed(() => sortTrades(loaded.value, sortKey.value, sortDesc.value))
const nextTrades = computed(() => olderLoaded.value ? olderNext.value : detail.value?.next ?? null)
const ratios = computed(() => (detail.value?.track_record?.days ?? 0) >= MIN_RATIO)
const unfinished = computed(() => {
  const value = card.value
  if (!value) return ''
  return [[value.open, 'open'], [value.pending, 'waiting to fill'], [value.results_pending, 'awaiting a sale price'], [value.resets, 'reset']]
    .filter(([count]) => count).map(([count, label]) => `${count} ${label}`).join(' · ')
})
const automationHref = routeHref('automation')
const pct = value => value.toFixed(2) + '%'
const dollars = value => money(value)
const when = value => value ? new Date(value).toLocaleString('en-US', {
  month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'America/New_York' }) + ' ET' : '—'
const day = value => value ? new Date(value + 'T12:00:00Z').toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC' }) : '—'
const reviewPending = review => !review || review.status === 'failed' || (review.status === 'ok' && !review.headline && (review.headline_attempts ?? 0) < 3)

async function loadRuns({ more = false } = {}) {
  const ticket = ++runTicket
  loadingRuns.value = !runs.value.length
  listLoads += 1
  try {
    const query = new URLSearchParams({ profile: props.profile.id })
    if (more && runsNext.value) query.set('before', runsNext.value)
    const data = await requestJson('/api/performance/runs?' + query)
    if (ticket !== runTicket) return
    runs.value = more ? [...runs.value, ...(data.runs ?? [])] : data.runs ?? []
    listGeneration += 1
    runsNext.value = data.next ?? null
    runsError.value = ''
    if (!more && !selectedId.value) selectedId.value = runs.value[0]?.id ?? ''
  } catch (cause) {
    if (ticket === runTicket) runsError.value = cause.message
  } finally {
    listLoads -= 1
    if (ticket === runTicket) loadingRuns.value = false
  }
}

async function loadDetail() {
  const ticket = ++detailTicket
  const seq = ++requestSeq
  const id = selectedId.value
  const wanted = session.value
  if (!id) { detail.value = null; return }
  if (detail.value?.run?.id !== id) detail.value = null
  loadingDetail.value = !detail.value
  try {
    const query = wanted ? '?' + new URLSearchParams({ session: wanted }) : ''
    const data = await requestJson('/api/performance/runs/' + encodeURIComponent(id) + query)
    if (ticket !== detailTicket || id !== selectedId.value || wanted !== session.value) return
    // While older pages are loaded or loading, every trade already loaded stays: new closes push the old first page's
    // tail past the new first page, and the older pages start after the old boundary. Otherwise the page replaces it.
    const keep = detail.value?.run?.id === id && (olderLoaded.value || loadingOlder.value)
    const reopened = (data.open_positions ?? []).map(item => item.id)
    known.value = mergeTrades(keep ? known.value : new Map(), data.trades, seq, reopened)
    detail.value = data
    detailError.value = ''
  } catch (cause) {
    if (ticket !== detailTicket) return
    detailError.value = cause.message
    if (detail.value?.run?.id !== id) { detail.value = null; known.value = new Map() }
  } finally {
    if (ticket === detailTicket) loadingDetail.value = false
  }
}

async function loadOlder() {
  const id = selectedId.value
  const cursor = nextTrades.value
  if (!cursor || loadingOlder.value) return
  const ticket = olderTicket
  const seq = ++requestSeq
  loadingOlder.value = true
  try {
    const data = await requestJson('/api/performance/runs/' + encodeURIComponent(id) + '?' + new URLSearchParams({ before: cursor }))
    if (ticket !== olderTicket || id !== selectedId.value) return
    known.value = mergeTrades(known.value, data.trades, seq)
    olderLoaded.value = true
    olderNext.value = data.next ?? null
  } catch (cause) {
    if (ticket === olderTicket && id === selectedId.value) detailError.value = cause.message
  } finally {
    if (ticket === olderTicket) loadingOlder.value = false
  }
}

// A large run's card is computed in the background; ask for those runs by id (wherever they now sit in the list) until
// every card is there.
async function refreshPendingCards() {
  if (polling || listLoads) return                       // an explicit list load is newer; let it land first
  polling = true
  const ticket = runTicket, generation = listGeneration
  const waiting = runs.value.filter(item => !item.card).map(item => item.id)
  try {
    for (let start = 0; start < waiting.length; start += RUN_PAGE) {
      const query = new URLSearchParams({ profile: props.profile.id, ids: waiting.slice(start, start + RUN_PAGE).join(',') })
      const data = await requestJson('/api/performance/runs?' + query)
      if (ticket !== runTicket || generation !== listGeneration || listLoads) return
      const ready = new Map((data.runs ?? []).filter(item => item.card).map(item => [item.id, item]))
      if (ready.size) runs.value = runs.value.map(item => !item.card && ready.has(item.id) ? { ...item, card: ready.get(item.id).card, sample: ready.get(item.id).sample } : item)
    }
  } catch {
    // The next tick asks again.
  } finally {
    polling = false
  }
}

function choose(id) {
  if (id !== selectedId.value) selectedId.value = id
}

function sortBy(key) {
  if (sortKey.value === key) sortDesc.value = !sortDesc.value
  else { sortKey.value = key; sortDesc.value = true }
}

function refresh() {
  loadRuns()
  loadDetail()
  loadMultiAssetPerformance()
}

watch(selectedId, id => {
  session.value = ''
  replay.value = null
  openDay.value = ''
  olderTicket += 1
  known.value = new Map()
  olderLoaded.value = false
  loadingOlder.value = false
  olderNext.value = null
  detailError.value = ''
  if (compareId.value === id) compareId.value = ''
  if (id) globalThis.history?.replaceState?.(null, '', routeHref('performance', { run: id }))
  loadDetail()
})
watch(session, (value, previous) => { if (value !== previous) loadDetail() })
watch(assetFilter, () => { if (showMultiAsset.value) loadMultiAssetPerformance() })
watch(() => props.profile.id, () => { selectedId.value = ''; runs.value = []; runsNext.value = null; detail.value = null; loadRuns(); loadMultiAssetPerformance() })

// Only the open run's detail polls: while it runs, or while a day still waits to be finalized or reviewed.
function tick() {
  if (document.hidden) return
  if (runs.value.some(item => !item.card)) refreshPendingCards()
  if (!detail.value) return
  if (run.value?.state === 'running' || detail.value.days.some(item => !item.final || reviewPending(item.review))) loadDetail()
}
onMounted(() => {
  loadRuns().then(() => { if (selectedId.value && !detail.value) loadDetail() })
  loadMultiAssetPerformance()
  timer = setInterval(tick, 60000)
})
onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <div class="performance-page" data-testid="performance-page">
    <div class="page-heading">
      <div>
        <span class="eyebrow">Paper money · Automation journal</span>
        <h1>Performance</h1>
        <p>How every paper automation run has done, trade by trade. The app computes every number from its own records;
          AI notes are suggestions and change nothing.</p>
      </div>
      <button type="button" :disabled="loadingRuns || loadingDetail" @click="refresh">Refresh</button>
    </div>

    <SpyComparison :profile="profile" />
    <div class="perf-asset-filter" role="group" aria-label="Asset class filter" data-testid="performance-asset-filter">
      <button v-for="[key, label] in ASSET_FILTERS" :key="key" type="button"
              :aria-pressed="assetFilter === key" @click="assetFilter = key">{{ label }}</button>
    </div>

    <section v-if="showMultiAsset" class="panel perf-panel" aria-labelledby="perf-ma" data-testid="performance-multi-asset">
      <div class="perf-run-heading">
        <h2 id="perf-ma">Multi-Asset Paper Accounts</h2>
        <span class="perf-muted">Crypto, Events, Futures, Forex &amp; Fixed Income / Commodities</span>
      </div>
      <p v-if="maPerfError" role="alert">{{ maPerfError }}</p>
      <p v-else-if="!maPerfItems.length" class="perf-muted">No paper accounts created in this asset class yet. Use the Markets menu to open a workspace.</p>
      <div v-else class="table-scroll">
        <table class="perf-table">
          <thead><tr>
            <th scope="col" class="text">Asset Class</th><th scope="col" class="text">Account</th>
            <th scope="col">Equity</th><th scope="col">Total P&amp;L</th><th scope="col">Closed</th>
            <th scope="col">Win Rate</th><th scope="col">PF</th><th scope="col">Fees</th>
            <th scope="col" class="text">Asset-Specific Metrics</th>
          </tr></thead>
          <tbody>
            <tr v-for="item in maPerfItems" :key="item.account.id">
              <th scope="row"><a class="perf-link" :href="maRouteFor(item.account.asset_class)">{{ item.account.symbol }} {{ item.account.asset_class.replace('_', ' ') }}</a></th>
              <td class="text">{{ item.account.name }}</td>
              <td>{{ money(Number(item.account.equity)) }}</td>
              <td :class="tone(Number(item.account.total_pnl))">{{ money(Number(item.account.total_pnl), true) }} <small>({{ item.account.total_pnl_pct }}%)</small></td>
              <td>{{ item.card.closed_trades }}<small v-if="item.card.open_positions"> +{{ item.card.open_positions }} open</small></td>
              <td>{{ item.card.win_rate == null ? '—' : item.card.win_rate.toFixed(1) + '%' }}</td>
              <td>{{ fixed(item.card.profit_factor) }}</td>
              <td>{{ money(item.card.total_fees) }}</td>
              <td class="text">
                <template v-if="item.account.asset_class === 'events'">
                  Brier: {{ item.card.brier_score == null ? '—' : item.card.brier_score }} ({{ item.card.settled_contracts ?? 0 }} settled)
                </template>
                <template v-else-if="item.account.asset_class === 'futures' || item.account.asset_class === 'forex'">
                  Long {{ money(item.card.long_pnl, true) }} · Short {{ money(item.card.short_pnl, true) }} · Peak Margin {{ money(item.card.peak_margin_used) }}
                </template>
                <template v-else>
                  Cost drag: {{ item.card.cost_drag_pct == null ? '—' : item.card.cost_drag_pct + '%' }}
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <template v-if="showEquities">
    <p v-if="runsError" role="alert">{{ runsError }}</p>
    <p v-else-if="loadingRuns" role="status">Loading runs…</p>
    <section v-else class="panel perf-panel" aria-labelledby="perf-runs">
      <h2 id="perf-runs">Runs</h2>
      <p v-if="!runs.length">No paper automation has run in this profile's portfolios yet. Start one from
        <a :href="automationHref">Paper Trade automation</a>.</p>
      <div v-else class="table-scroll">
        <table class="perf-table" data-testid="performance-runs">
          <thead><tr>
            <th scope="col" class="text">Strategy</th><th scope="col" class="text">Portfolio</th><th scope="col" class="text">State</th>
            <th scope="col" class="text">Started</th><th scope="col">Trades</th><th scope="col">Win rate</th><th scope="col">Net</th>
            <th scope="col">PF</th><th scope="col">Expectancy</th><th scope="col">Cost drag</th><th scope="col">Return</th><th scope="col">SPY</th>
          </tr></thead>
          <tbody>
            <tr v-for="item in runs" :key="item.id" :class="{ selected: item.id === selectedId }">
              <th scope="row"><button type="button" class="perf-link perf-row-button" :aria-pressed="item.id === selectedId"
                  @click="choose(item.id)">{{ item.label }}</button> <small>{{ item.interval }}{{ item.tier ? ' · ' + item.tier.replace('_', ' ') : '' }}</small></th>
              <td class="text">{{ item.portfolio_symbol }} {{ item.portfolio || '—' }}</td>
              <td class="text">{{ runState(item.state) }}</td>
              <td class="text">{{ when(item.started_at) }}</td>
              <template v-if="item.card">
                <td>{{ item.card.trades }}<small v-if="item.card.open"> +{{ item.card.open }} open</small><small v-if="item.sample"> sample</small></td>
                <td>{{ percent(item.card.win_rate, { rate: true, signed: false, places: 1 }) }}</td>
                <td :class="tone(item.card.net_pnl)">{{ money(item.card.net_pnl, true) }}</td>
                <td>{{ fixed(item.card.profit_factor) }}</td>
                <td :class="tone(item.card.expectancy_r)">{{ rMultiple(item.card.expectancy_r) }}</td>
                <td>{{ percent(item.card.cost_drag_pct, { signed: false }) }}</td>
              </template>
              <td v-else colspan="6" class="text">Large run: its card is computed in the background within a minute.</td>
              <td :class="tone(item.days.return_pct)">{{ percent(item.days.return_pct) }}</td>
              <td>{{ percent(item.days.spy_return_pct) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <button v-if="runsNext" type="button" class="perf-more" @click="loadRuns({ more: true })">Load older runs</button>
    </section>

    <p v-if="detailError" role="alert">{{ detailError }}</p>
    <p v-else-if="loadingDetail" role="status">Loading the run…</p>
    <template v-if="detail && run && !loadingDetail">
      <section class="panel perf-panel" aria-labelledby="perf-card" data-testid="performance-card">
        <div class="perf-run-heading">
          <h2 id="perf-card">{{ run.label }} · {{ run.portfolio || 'Portfolio' }}</h2>
          <span>{{ run.interval }}<template v-if="run.tier"> · tier {{ run.tier.replace('_', ' ') }}</template>
            · {{ runState(run.state) }} · since {{ when(run.started_at) }}</span>
          <a :href="automationHref" @click="emit('select', run.book)">Open in Paper Trade automation</a>
        </div>
        <p v-if="run.playbooks?.length" class="perf-muted">Playbooks: {{ run.playbooks.join(', ') }}</p>
        <dl class="perf-tiles">
          <div><dt>Net realized</dt><dd :class="tone(card.net_pnl)">{{ money(card.net_pnl, true) }}</dd></div>
          <div><dt>Finished trades</dt><dd>{{ card.trades }} <small>{{ card.wins }}W · {{ card.losses }}L</small></dd></div>
          <div><dt>Win rate</dt><dd>{{ percent(card.win_rate, { rate: true, signed: false, places: 1 }) }}</dd></div>
          <div><dt>Profit factor</dt><dd>{{ fixed(card.profit_factor) }}</dd></div>
          <div><dt>Expectancy</dt><dd :class="tone(card.expectancy_r)">{{ rMultiple(card.expectancy_r) }} <small>{{ card.r_trades }} with risk</small></dd></div>
          <div><dt>Avg win / loss</dt><dd>{{ money(card.avg_win) }} / {{ money(card.avg_loss) }}</dd></div>
          <div><dt>Best / worst</dt><dd>{{ money(card.best, true) }} / {{ money(card.worst, true) }}</dd></div>
          <div><dt>Realized drawdown</dt><dd>{{ money(card.realized_drawdown) }} <small>longest losing streak {{ card.max_consecutive_losses }}</small></dd></div>
          <div><dt>Avg excursion</dt><dd>{{ rMultiple(card.avg_mae_r == null ? null : -card.avg_mae_r) }} / {{ rMultiple(card.avg_mfe_r) }} <small>against / for</small></dd></div>
          <div><dt>Entry slippage</dt><dd>{{ money(card.slippage_cost) }} <small>cost drag {{ percent(card.cost_drag_pct, { signed: false }) }}</small></dd></div>
          <div><dt>Avg hold</dt><dd>{{ minutes(card.avg_hold_minutes) }}</dd></div>
          <div><dt>Sessions</dt><dd>{{ detail.days_summary.sessions }} <small>return {{ percent(detail.days_summary.return_pct) }} · SPY {{ percent(detail.days_summary.spy_return_pct) }}</small></dd></div>
          <div><dt>Max drawdown</dt><dd>{{ percent(detail.days_summary.max_drawdown_pct, { signed: false }) }}</dd></div>
          <div><dt>Sharpe / Sortino</dt><dd v-if="ratios">{{ fixed(detail.track_record.sharpe) }} / {{ fixed(detail.track_record.sortino) }}</dd>
            <dd v-else>— <small>after {{ MIN_RATIO }} sessions</small></dd></div>
        </dl>
        <p v-if="unfinished" class="perf-muted">Not scored yet: {{ unfinished }}.<template v-if="card.unfinished_settled != null">
          Their settled sales so far: {{ money(card.unfinished_settled, true) }}.</template></p>
        <p v-if="detail.sample" class="perf-muted">This card covers the newest {{ detail.sample.toLocaleString('en-US') }} closed trades.</p>
        <figure v-if="chartEngine === 'bullward' && (curves.length || realized.length)" class="perf-curve">
          <figcaption v-if="curves.length"><span class="run-swatch">Run</span> · <span>SPY</span> cumulative return by session</figcaption>
          <figcaption v-else>Cumulative realized P&amp;L by exit (no finished session yet)</figcaption>
          <BullChart :lines="curves.length ? curves : realized" :price-format="curves.length ? pct : dollars" :tools="false" :wheel="false" height="180px"
                     :label="curves.length ? 'Cumulative run and SPY returns by session' : 'Cumulative realized profit and loss by exit'" />
        </figure>
        <p v-else-if="finals.length" class="perf-muted">{{ finals.length }} finished {{ finals.length === 1 ? 'session' : 'sessions' }}:
          run {{ percent(detail.days_summary.return_pct) }} · SPY {{ percent(detail.days_summary.spy_return_pct) }}. The return curve appears after {{ MIN_CURVE }} sessions.</p>
      </section>

      <section class="panel perf-panel" aria-labelledby="perf-days" data-testid="performance-days">
        <h2 id="perf-days">Daily record</h2>
        <p v-if="!detail.days.length">No session has finished yet. Each session's record and AI review appear after the close.</p>
        <div v-else class="table-scroll">
          <table class="perf-table">
            <thead><tr><th scope="col" class="text">Session</th><th scope="col">Net</th><th scope="col">Return</th><th scope="col">SPY</th>
              <th scope="col">Trades</th><th scope="col">W / L</th><th scope="col">PF</th><th scope="col">Expectancy</th><th scope="col">Avg hold</th>
              <th scope="col">Streak</th><th scope="col">Drawdown</th><th scope="col" title="Exit fills booked this session">Fills</th>
              <th scope="col">Skipped</th><th scope="col" class="text">Review</th></tr></thead>
            <tbody>
              <template v-for="row in detail.days" :key="row.session">
                <tr>
                  <th scope="row">{{ day(row.session) }}<small v-if="!row.final"> in progress</small></th>
                  <td v-if="row.final" :class="tone(row.net_pnl)">{{ money(row.net_pnl, true) }}</td>
                  <td v-else :class="tone(row.realized_pnl)" title="Realized so far from finished trades">{{ money(row.realized_pnl, true) }}</td>
                  <td :class="tone(row.return_pct)">{{ percent(row.return_pct) }}</td>
                  <td>{{ percent(row.spy_return_pct) }}</td>
                  <td>{{ row.card.trades }}<small v-if="row.card.results_pending"> +{{ row.card.results_pending }} unpriced</small></td>
                  <td>{{ row.card.wins }} / {{ row.card.losses }}</td>
                  <td>{{ fixed(row.card.profit_factor) }}</td>
                  <td :class="tone(row.card.expectancy_r)">{{ rMultiple(row.card.expectancy_r) }}</td>
                  <td>{{ minutes(row.card.avg_hold_minutes) }}</td>
                  <td>{{ row.card.max_consecutive_losses }}</td>
                  <td>{{ money(row.card.realized_drawdown) }}</td>
                  <td>{{ row.exit_fills ?? '—' }}</td>
                  <td>{{ row.gate_rejections ?? '—' }}<small v-if="row.loss_limit_hit" class="perf-warn"> loss limit</small></td>
                  <td class="text">
                    <button v-if="row.review?.status === 'ok'" type="button" class="perf-link" :aria-expanded="openDay === row.session"
                            @click="openDay = openDay === row.session ? '' : row.session">{{ row.review.headline?.text || 'Read the review' }}</button>
                    <span v-else class="perf-muted">{{ reviewNote(row) }}</span>
                  </td>
                </tr>
                <tr v-if="openDay === row.session && row.review?.status === 'ok'" class="perf-review-row">
                  <td colspan="14" class="text">
                    <div class="perf-review" data-testid="performance-review">
                      <p>{{ row.review.summary }}</p>
                      <div v-if="row.review.went_well?.length"><strong>Went well</strong><ul><li v-for="(text, index) in row.review.went_well" :key="index">{{ text }}</li></ul></div>
                      <div v-if="row.review.went_wrong?.length"><strong>Went wrong</strong><ul><li v-for="(text, index) in row.review.went_wrong" :key="index">{{ text }}</li></ul></div>
                      <div v-if="row.review.lessons?.length"><strong>Lessons</strong><ul><li v-for="(text, index) in row.review.lessons" :key="index">{{ text }}</li></ul></div>
                      <div v-if="row.review.experiments?.length"><strong>Worth testing</strong><ul>
                        <li v-for="(item, index) in row.review.experiments" :key="index"><code>{{ item.playbook }}</code> {{ item.idea }}</li></ul></div>
                      <p class="perf-muted">AI review ({{ row.review.provider }}) from the app's numbers. A suggestion only; nothing changed.</p>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </section>

      <section class="panel perf-panel" aria-labelledby="perf-breakdowns">
        <div class="perf-run-heading">
          <h2 id="perf-breakdowns">Breakdown</h2>
          <span class="perf-tabs" role="group" aria-label="Group finished trades by">
            <button v-for="[key, label] in BREAKDOWNS" :key="key" type="button" :aria-pressed="breakdownKey === key" @click="breakdownKey = key">{{ label }}</button>
          </span>
        </div>
        <p v-if="!detail.breakdowns[breakdownKey]?.length">No finished trades yet.</p>
        <div v-else class="table-scroll">
          <table class="perf-table" data-testid="performance-breakdown">
            <thead><tr><th scope="col" class="text">{{ BREAKDOWNS.find(([key]) => key === breakdownKey)[1] }}</th><th scope="col">Trades</th><th scope="col">Win rate</th>
              <th scope="col">Net</th><th scope="col">PF</th><th scope="col">Expectancy</th><th scope="col">Avg hold</th><th scope="col">Against / for</th></tr></thead>
            <tbody>
              <tr v-for="row in detail.breakdowns[breakdownKey]" :key="row.key">
                <th scope="row">{{ breakdownKey === 'exit_reason' ? exitLabel(row.key) : row.key }}</th>
                <td>{{ row.trades }}</td><td>{{ percent(row.win_rate, { rate: true, signed: false, places: 1 }) }}</td>
                <td :class="tone(row.net_pnl)">{{ money(row.net_pnl, true) }}</td><td>{{ fixed(row.profit_factor) }}</td>
                <td :class="tone(row.expectancy_r)">{{ rMultiple(row.expectancy_r) }}</td><td>{{ minutes(row.avg_hold_minutes) }}</td>
                <td>{{ rMultiple(row.avg_mae_r == null ? null : -row.avg_mae_r) }} / {{ rMultiple(row.avg_mfe_r) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section class="panel perf-panel" aria-labelledby="perf-trades" data-testid="performance-trades">
        <h2 id="perf-trades">Trades</h2>
        <p class="perf-muted">Against / for: how far price went against and for the trade while it was open, in R (the planned risk of
          the units that filled). Shares only. Kept: the share of the best open profit a winner kept.</p>
        <p v-if="!trades.length">No closed trades yet.</p>
        <div v-else class="table-scroll">
          <table class="perf-table">
            <thead><tr>
              <th scope="col" class="text"><button type="button" class="perf-sort" @click="sortBy('closed')">Exit</button></th>
              <th scope="col" class="text"><button type="button" class="perf-sort" @click="sortBy('symbol')">Ticker</button></th>
              <th scope="col" class="text"><button type="button" class="perf-sort" @click="sortBy('playbook')">Playbook</button></th>
              <th scope="col">Qty</th><th scope="col">Entry</th><th scope="col">Exit price</th>
              <th scope="col"><button type="button" class="perf-sort" @click="sortBy('realized')">P&amp;L</button></th>
              <th scope="col"><button type="button" class="perf-sort" @click="sortBy('r')">R</button></th>
              <th scope="col"><button type="button" class="perf-sort" @click="sortBy('mae_r')">Against</button></th>
              <th scope="col"><button type="button" class="perf-sort" @click="sortBy('mfe_r')">For</button></th>
              <th scope="col">Kept</th><th scope="col">Slippage</th>
              <th scope="col"><button type="button" class="perf-sort" @click="sortBy('hold')">Hold</button></th>
              <th scope="col" class="text">Exit reason</th>
            </tr></thead>
            <tbody>
              <tr v-for="item in trades" :key="item.id" :class="{ selected: replay?.id === item.id }">
                <th scope="row"><button type="button" class="perf-link perf-row-button" :aria-pressed="replay?.id === item.id"
                    :aria-label="`Replay the ${item.symbol} trade that closed ${when(item.closed_at)}`" @click="replay = item">{{ when(item.closed_at) }}</button></th>
                <td class="text">{{ item.symbol }}<small v-if="item.instrument === 'option'"> option</small></td>
                <td class="text">{{ item.playbook || '—' }}</td>
                <td>{{ item.quantity }}<small v-if="item.planned_quantity && item.planned_quantity !== item.quantity"> of {{ item.planned_quantity }}</small></td>
                <td>{{ fixed(item.entry_price) }}</td><td>{{ fixed(item.exit_price) }}</td>
                <td v-if="item.finished" :class="tone(item.realized)">{{ money(item.realized, true) }}</td>
                <td v-else class="text perf-muted">{{ item.reset ? 'reset' : 'awaiting price' }}</td>
                <td :class="tone(item.r)">{{ rMultiple(item.r) }}</td>
                <td>{{ rMultiple(item.mae_r == null ? null : -item.mae_r) }}</td><td>{{ rMultiple(item.mfe_r) }}</td>
                <td>{{ item.captured == null ? '—' : percent(item.captured, { rate: true, signed: false, places: 0 }) }}</td>
                <td>{{ item.slippage_cost == null ? '—' : money(item.slippage_cost) }}</td>
                <td>{{ minutes(item.hold_minutes) }}</td>
                <td class="text">{{ exitLabel(item.exit_reason) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <button v-if="nextTrades" type="button" class="perf-more" :disabled="loadingOlder" @click="loadOlder">Load older trades</button>
        <TradeReplay v-if="replay" :key="replay.id" :trade="replay" :run="run.id" @close="replay = null" />
      </section>

      <section v-if="detail.open_positions?.length" class="panel perf-panel" aria-labelledby="perf-open">
        <h2 id="perf-open">Open positions</h2>
        <div class="table-scroll">
          <table class="perf-table">
            <thead><tr><th scope="col" class="text">Opened</th><th scope="col" class="text">Ticker</th><th scope="col" class="text">State</th>
              <th scope="col">Held</th><th scope="col">Entry</th><th scope="col">Stop</th><th scope="col">Target</th><th scope="col">Settled so far</th></tr></thead>
            <tbody>
              <tr v-for="item in detail.open_positions" :key="item.id">
                <th scope="row">{{ when(item.opened_at) }}</th>
                <td class="text">{{ item.symbol }}<small v-if="item.instrument === 'option'"> option</small></td>
                <td class="text">{{ item.status === 'pending' ? 'waiting to fill' : item.status.replaceAll('_', ' ') }}</td>
                <td>{{ item.held_quantity || '—' }}</td><td>{{ fixed(item.entry_price) }}</td><td>{{ fixed(item.stop) }}</td>
                <td>{{ fixed(item.target) }}</td><td :class="tone(item.settled)">{{ money(item.settled, true) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section class="panel perf-panel" aria-labelledby="perf-session" data-testid="performance-session">
        <div class="perf-run-heading">
          <h2 id="perf-session">Why entries were skipped</h2>
          <label v-if="detail.sessions?.length">Session
            <select :value="detail.session" @change="session = $event.target.value">
              <option v-for="item in detail.sessions" :key="item" :value="item">{{ day(item) }}</option>
            </select></label>
        </div>
        <p v-if="!detail.refusals.count">No skipped entry checks recorded for {{ day(detail.session) }}.</p>
        <template v-else>
          <p class="perf-muted">{{ detail.refusals.count.toLocaleString('en-US') }} checks on {{ day(detail.session) }} did not lead to an
            order{{ detail.refusals.capped ? ' (count capped)' : '' }}. Most common reasons:</p>
          <ol class="perf-reasons"><li v-for="row in detail.refusals.top" :key="row.reason"><span>{{ row.reason }}</span><strong>{{ row.count.toLocaleString('en-US') }}</strong></li></ol>
        </template>
        <h3>Rejected orders on {{ day(detail.session) }}</h3>
        <p v-if="!detail.anomalies.length" class="perf-muted">None.</p>
        <ul v-else class="perf-problems">
          <li v-for="(item, index) in detail.anomalies" :key="index"><strong>{{ item.symbol }}</strong><template v-if="item.detail"> · {{ item.detail }}</template></li>
        </ul>
        <h3>Needs attention now</h3>
        <p v-if="!detail.current_problems?.length" class="perf-muted">No position is stuck in an error or an unresolved exit.</p>
        <ul v-else class="perf-problems">
          <li v-for="(item, index) in detail.current_problems" :key="index"><strong>{{ item.kind.replaceAll('_', ' ') }}</strong> · {{ item.symbol }}<template v-if="item.detail"> · {{ item.detail }}</template></li>
        </ul>
      </section>

      <section class="panel perf-panel" aria-labelledby="perf-drift">
        <h2 id="perf-drift">Paper vs backtest</h2>
        <p v-if="!detail.baselines.length" class="perf-muted">Appears once a playbook has five finished paper trades on one ticker. It compares with
          the backtest of the same family, ticker, horizon and interval only.</p>
        <div v-for="item in detail.baselines" :key="item.playbook + item.symbol" class="perf-drift">
          <h3>{{ item.playbook }} · {{ item.symbol }} <small>{{ item.paper_trades }} paper trades<template v-if="item.backtest_trades"> · {{ item.backtest_trades }} backtest ({{ item.family }}, {{ item.horizon }} {{ item.interval }})</template></small></h3>
          <p v-if="item.note" class="perf-muted">{{ item.note }}</p>
          <table v-else class="perf-table">
            <thead><tr><th scope="col" class="text">Metric</th><th scope="col">Paper</th><th scope="col">Backtest</th><th scope="col">Difference</th></tr></thead>
            <tbody><tr v-for="row in item.rows" :key="row.metric"><th scope="row">{{ row.label }}</th>
              <td>{{ fixed(row.paper, 3) }}</td><td>{{ fixed(row.backtest, 3) }}</td><td :class="tone(row.difference)">{{ fixed(row.difference, 3) }}</td></tr></tbody>
          </table>
        </div>
      </section>

      <section v-if="runs.length > 1" class="panel perf-panel" aria-labelledby="perf-compare">
        <div class="perf-run-heading">
          <h2 id="perf-compare">Compare</h2>
          <label>With <select v-model="compareId"><option value="">Choose a run…</option>
            <option v-for="item in runs.filter(other => other.id !== selectedId)" :key="item.id" :value="item.id">{{ item.label }} · {{ item.portfolio }} · {{ item.interval }}</option>
          </select></label>
        </div>
        <table v-if="comparison.length" class="perf-table perf-compare" data-testid="performance-compare">
          <thead><tr><th scope="col" class="text">Metric</th><th scope="col">{{ selectedRun.label }} · {{ selectedRun.portfolio }}</th><th scope="col">{{ compareRun.label }} · {{ compareRun.portfolio }}</th></tr></thead>
          <tbody>
            <tr v-for="row in comparison" :key="row.key"><th scope="row">{{ row.label }}</th>
              <td :class="{ better: row.better === 'left' }">{{ row.left }}</td><td :class="{ better: row.better === 'right' }">{{ row.right }}</td></tr>
            <tr><th scope="row">Return vs SPY</th>
              <td>{{ percent(selectedRun.days.return_pct) }} / {{ percent(selectedRun.days.spy_return_pct) }}</td>
              <td>{{ percent(compareRun.days.return_pct) }} / {{ percent(compareRun.days.spy_return_pct) }}</td></tr>
          </tbody>
        </table>
      </section>

      <p v-for="note in detail.notes" :key="note" class="perf-muted perf-note">{{ note }}</p>
    </template>
    </template>
  </div>
</template>

<style scoped>
.performance-page { font-variant-numeric: tabular-nums; }
.perf-panel { padding: 12px 14px; margin-bottom: 14px; }
.perf-panel h2 { margin: 0 0 8px; font-size: 14px; }
.perf-panel h3 { margin: 12px 0 6px; font-size: 13px; }
.perf-run-heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 14px; margin-bottom: 6px; }
.perf-run-heading h2 { margin: 0; }
.perf-run-heading > span, .perf-run-heading > label { color: var(--term-text-muted, #52606d); font-size: 12px; }
.perf-run-heading > a, .perf-run-heading > label { margin-left: auto; font-size: 12px; }
.perf-muted { color: var(--term-text-muted, #52606d); font-size: 12px; margin: 4px 0; }
.perf-warn { color: var(--term-warn, #b45309); }
.perf-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.perf-table th, .perf-table td { padding: 4px 8px; border-bottom: 1px solid var(--term-border, #e2e8f0); text-align: right; white-space: nowrap; }
.perf-table thead th { color: var(--term-text-muted, #52606d); font-weight: 500; font-size: 11px; text-transform: uppercase; letter-spacing: .02em; }
.perf-table tbody th { text-align: left; font-weight: 600; }
.perf-table td { font-family: var(--term-mono, ui-monospace, monospace); }
.perf-table .text, .perf-table td.text { text-align: left; font-family: inherit; }
.perf-table small { color: var(--term-text-muted, #52606d); font-weight: 400; }
.perf-table thead th.text { text-align: left; }
.perf-table tbody tr.selected { background: var(--term-accent-soft, #eff6ff); }
.perf-table .perf-row-button { font-weight: 600; white-space: nowrap; }
.perf-row-button:hover, .perf-row-button:focus-visible { color: var(--term-accent, #1d4ed8); text-decoration: underline; }
.perf-more { margin-top: 8px; font-size: 12px; }
.perf-sort, .perf-link { border: 0; background: none; padding: 0; font: inherit; color: inherit; cursor: pointer; text-transform: inherit; }
.perf-link { color: var(--term-accent, #1d4ed8); text-align: left; white-space: normal; }
.perf-tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); margin: 8px 0;
  border-top: 1px solid var(--term-border, #e2e8f0); border-left: 1px solid var(--term-border, #e2e8f0); }
.perf-tiles > div { background: var(--term-surface, #fff); padding: 6px 8px; border-right: 1px solid var(--term-border, #e2e8f0);
  border-bottom: 1px solid var(--term-border, #e2e8f0); }
.perf-tiles dt { font-size: 11px; color: var(--term-text-muted, #52606d); text-transform: uppercase; letter-spacing: .02em; }
.perf-tiles dd { margin: 2px 0 0; font-family: var(--term-mono, ui-monospace, monospace); font-size: 13px; font-weight: 600; }
.perf-tiles small { display: block; font-family: inherit; font-weight: 400; font-size: 11px; color: var(--term-text-muted, #52606d); }
.perf-curve { margin: 10px 0 0; }
.perf-curve figcaption { font-size: 12px; color: var(--term-text-muted, #52606d); margin-bottom: 4px; }
.perf-curve .run-swatch { color: #5587ca; }
.perf-tabs { display: inline-flex; gap: 2px; }
.perf-tabs button { padding: 1px 8px; border: 1px solid transparent; border-radius: var(--term-radius, 3px); background: transparent; font-size: 11px; font-weight: 600;
  color: var(--term-text-muted, #52606d); }
.perf-tabs button[aria-pressed='true'] { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); color: var(--term-accent, #1d4ed8); }
.perf-review { white-space: normal; max-width: 72ch; font-size: 12px; padding: 4px 0; }
.perf-review ul { margin: 2px 0 6px; padding-left: 18px; }
.perf-reasons { margin: 4px 0; padding-left: 20px; font-size: 12px; }
.perf-reasons li span { display: inline-block; min-width: 60%; }
.perf-reasons li strong { font-family: var(--term-mono, ui-monospace, monospace); }
.perf-problems { font-size: 12px; padding-left: 18px; }
.perf-compare td.better { font-weight: 700; color: var(--term-accent, #1d4ed8); }
.perf-note { margin: 2px 0; }
.perf-asset-filter { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
.perf-asset-filter button { padding: 4px 10px; border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 5px; background: transparent; font-size: 12px; font-weight: 600; cursor: pointer; }
.perf-asset-filter button[aria-pressed="true"] { border-color: var(--term-accent, #1d4ed8); background: var(--term-accent-soft, #eff6ff); color: var(--term-accent, #1d4ed8); }
</style>
