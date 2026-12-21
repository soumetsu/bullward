<script setup>
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { postJson, putJson, requestJson } from '../api'
import { routeHref } from '../routes'

const props = defineProps({ profile: { type: String, required: true }, book: { type: String, default: null } })
const membership = ref(null)
const saving = ref(false)
const scan = ref(null)
const error = ref('')
const busy = ref(false)
const scannerEnabled = ref(true)
let timer
let nextManual = 0
let membershipRequest = 0
const path = () => '/api/ai/scanner/' + encodeURIComponent(props.profile)
const portfolioPath = () => props.book ? path() + '/portfolios/' + encodeURIComponent(props.book) : null

async function loadMembership() {
  const target = portfolioPath()
  if (!target || saving.value) return
  const request = ++membershipRequest
  try {
    const data = await requestJson(target)
    if (target === portfolioPath() && request === membershipRequest) membership.value = data
  } catch (cause) {
    if (target === portfolioPath() && request === membershipRequest) error.value = cause.message
  }
}

async function changeMembership(event) {
  const target = portfolioPath()
  const run = membership.value?.run_id
  if (!target || !run || saving.value) return
  const enabled = event.target.checked
  event.target.checked = membership.value.enabled
  saving.value = true
  membershipRequest += 1
  error.value = ''
  try {
    const data = await putJson(target, { run_id: run, enabled })
    if (target === portfolioPath()) membership.value = data
  } catch (cause) {
    if (target === portfolioPath()) error.value = cause.message
  } finally {
    saving.value = false
    if (target !== portfolioPath()) await loadMembership()
  }
}

async function load() {
  const profile = props.profile
  try {
    const [data, settings] = await Promise.all([requestJson(path()), requestJson('/api/ai/scanner/settings')])
    if (profile === props.profile && !busy.value) {
      scan.value = data
      scannerEnabled.value = settings.enabled
    }
  } catch (cause) {
    if (profile === props.profile) error.value = cause.message
  }
}

async function run() {
  if (busy.value || Date.now() < nextManual) return
  const profile = props.profile
  busy.value = true
  error.value = ''
  try {
    const data = await postJson(path(), {})
    if (profile === props.profile) {
      scan.value = data
      await loadMembership()
    }
    nextManual = Date.now() + 60000
  } catch (cause) {
    if (profile === props.profile) error.value = cause.message
  } finally {
    busy.value = false
  }
}

function value(number, suffix = '', precision = 2) {
  return number == null ? '—' : number.toFixed(precision) + suffix
}

watch(() => props.profile, () => { scan.value = null; nextManual = 0; error.value = ''; load() })
watch(portfolioPath, () => {
  membershipRequest += 1
  membership.value = null
  loadMembership()
}, { immediate: true })
onMounted(() => {
  load()
  timer = setInterval(() => { load(); loadMembership() }, 30000)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <section class="panel tool-panel quick-scanner" aria-labelledby="scanner-heading" data-testid="watchlist-scanner">
    <header class="scanner-header">
      <div>
        <h2 id="scanner-heading">Watchlist scanner</h2>
        <p v-if="scan?.finished_at">Last scan <time :datetime="scan.finished_at">{{ new Date(scan.finished_at).toLocaleString() }}</time></p>
      </div>
      <button :disabled="busy || !scannerEnabled" @click="run">{{ busy ? 'Scanning…' : 'Run scan' }}</button>
    </header>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="membership?.run_id" class="scanner-membership">
      <label>
        <input type="checkbox" :checked="membership.enabled" :disabled="saving" @change="changeMembership">
        Automatically add and remove tickers for this paper run
      </label>
      <p>Up to three scanner tickers. Turning this off keeps the current tickers.</p>
      <p v-if="membership.managed_symbols.length">Scanner tickers · {{ membership.managed_symbols.join(', ') }}</p>
      <details v-if="membership.changes.length">
        <summary>Recent ticker changes</summary>
        <ul>
          <li v-for="change in membership.changes" :key="change.scan_id + ':' + change.symbol">
            {{ change.action === 'added' ? 'Added' : 'Removed' }} {{ change.symbol }} ·
            <time :datetime="change.at">{{ new Date(change.at).toLocaleString() }}</time>
            <span v-if="change.reason"> · {{ change.reason }}</span>
          </li>
        </ul>
      </details>
      <details v-if="membership.exclusions?.length">
        <summary>Skipped overlapping / unsuitable tickers ({{ membership.exclusions.length }})</summary>
        <ul>
          <li v-for="item in membership.exclusions" :key="item.symbol + ':' + item.at">
            <strong>{{ item.symbol }}</strong> · {{ item.reason }}
          </li>
        </ul>
      </details>
    </div>
    <p v-if="!scannerEnabled">Scanner paused in AI providers settings.</p>
    <p v-else-if="scan?.status === 'deterministic'">Ranked by Python · DeepSeek unavailable</p>
    <p v-else-if="scan?.status === 'no_data'">Waiting for cached market bars.</p>
    <p v-else-if="scan?.status === 'error'">The last scan failed.</p>
    <p v-else-if="scan?.status === 'complete' && !scan.rows.length">No fresh signals or unusual statistics.</p>
    <p v-else-if="!scan?.finished_at">Waiting for the first scan.</p>
    <ul v-if="scan?.rows?.length" class="scanner-rows">
      <li v-for="row in scan.rows" :key="row.symbol" :data-symbol="row.symbol">
        <div class="scanner-row-head">
          <strong>{{ row.symbol }}</strong>
          <span>
            Score {{ row.score }}
            <template v-if="row.composite_score != null"> · Rank {{ value(row.composite_score, '', 0) }}/100</template>
            · {{ row.trend }} trend
            <template v-if="row.excluded"> · Overlap / skipped</template>
          </span>
          <div class="scanner-actions">
            <a :href="routeHref('live', { symbol: row.symbol })">Open chart</a>
            <a :href="routeHref('automation', { symbol: row.symbol })">Add to automation</a>
          </div>
        </div>
        <dl class="scanner-metrics">
          <div><dt>Change</dt><dd>{{ value(row.change_pct, '%') }}</dd></div>
          <div><dt>Gap</dt><dd>{{ value(row.gap_pct, '%') }}</dd></div>
          <div><dt>Rel vol</dt><dd>{{ value(row.relative_volume, '×') }}</dd></div>
          <div><dt>ATR</dt><dd>{{ value(row.atr_pct, '%') }}</dd></div>
          <div><dt>RSI</dt><dd>{{ value(row.rsi, '', 1) }}</dd></div>
          <div><dt>vs SPY</dt><dd>{{ value(row.relative_strength_pct, ' pp') }}</dd></div>
          <div><dt>Spread</dt><dd>{{ value(row.spread_pct, '%') }}</dd></div>
        </dl>
        <p v-if="row.breakout || Object.keys(row.signals).length" class="scanner-signals">
          <span v-if="row.breakout">Breakout {{ row.breakout }}</span>
          <span v-for="(direction, name) in row.signals" :key="name">{{ name }} {{ direction }}</span>
        </p>
        <p v-if="row.excluded && row.excluded_reason" class="scanner-label">
          <strong>Excluded</strong> · {{ row.excluded_reason }}
        </p>
        <p v-else-if="row.selection_reason" class="scanner-label">
          {{ row.selection_reason }}
        </p>
        <p v-if="row.label" class="scanner-label">
          <strong>DeepSeek</strong> · {{ row.label.regime }} · {{ row.label.strategy }} ·
          {{ value(row.label.attention) }} attention<span v-if="row.label.catalyst"> · Catalyst</span>
          <span v-if="row.label.reason"> · {{ row.label.reason }}</span>
        </p>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.quick-scanner { margin-block: 1rem; min-width: 0; overflow-wrap: anywhere; }
.scanner-header, .scanner-row-head, .scanner-actions, .scanner-signals {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: .35rem .8rem;
}
.scanner-header { justify-content: space-between; }
.scanner-header h2, .quick-scanner p { margin: .3rem 0; }
.scanner-header p, .scanner-label, .scanner-row-head span { color: var(--term-text-muted); font-size: .8rem; }
.scanner-rows { list-style: none; margin: .7rem 0 0; padding: 0; max-height: 32rem; overflow: auto; }
.scanner-rows li { border-top: 1px solid var(--term-border); padding: .6rem .2rem; }
.scanner-row-head strong, .scanner-metrics, .scanner-signals { font-family: var(--term-mono); }
.scanner-actions { font-size: .8rem; margin-left: auto; }
.scanner-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(4.25rem, 1fr)); gap: .35rem; margin: .5rem 0; font-size: .8rem; }
.scanner-metrics dt { color: var(--term-text-muted); font-size: .72rem; }
.scanner-metrics dd { margin: .15rem 0 0; }
.scanner-signals { font-size: .75rem; }
@media (max-width: 480px) { .scanner-actions { margin-left: 0; } }
</style>
