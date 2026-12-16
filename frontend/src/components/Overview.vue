<script setup>
import MarketTrend from './MarketTrend.vue'
import NewsPanel from './NewsPanel.vue'
import SchwabStatus from './SchwabStatus.vue'
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { postJson, requestJson } from '../api'
import { dayChange, money } from '../portfolioFormatting'
import { chartHref, routeHref } from '../routes'

const props = defineProps({
  technical: Boolean, market: Object, profile: Object, portfolios: Array, holdings: Array,
  sessions: Object, labels: Object, resume: Boolean, engineTelemetry: Object, symbol: String,
})
const emit = defineEmits(['select', 'refresh-telemetry'])
const expanded = ref(false)
const ranked = computed(() => (props.holdings ?? []).map(h => ({
  ...h, total: h.price == null ? null : h.price * h.shares,
})).sort((a,b) => (b.total ?? -1) - (a.total ?? -1) || a.symbol.localeCompare(b.symbol)))
const now = ref(Date.now())
const localStatus = ref(null)
const localFailed = ref(false)
const usingSharedStatus = computed(() => Boolean(props.technical && props.engineTelemetry))
const status = computed(() => usingSharedStatus.value ? props.engineTelemetry.status : localStatus.value)
const failed = computed(() => usingSharedStatus.value
  ? (props.engineTelemetry.phase === 'offline' || props.engineTelemetry.phase === 'degraded')
  : localFailed.value)
const statusError = computed(() => usingSharedStatus.value ? props.engineTelemetry.error : '')
const liveHref = routeHref('live')
const paperChartHref = chartHref({ paperFeed: true })
const replayHref = routeHref('replay')
const backtestHref = routeHref('backtest')
const technicalHref = routeHref('technical')
const paperHref = routeHref('paper')
const paperResult = ref(null)
const checkingPaper = ref(false)
const paperError = ref('')
async function checkPaper() {
  checkingPaper.value = true
  paperResult.value = null
  paperError.value = ''
  try {
    paperResult.value = await postJson('/api/status/webull-paper', {})
  } catch (error) {
    paperError.value = error.message
  } finally {
    checkingPaper.value = false
  }
}
function paperStatus(result) {
  if (result.status === 'ok') return result.count + ' returned'
  if (result.status === 'unconfigured') return 'PaperTrade key pair unavailable'
  return describe(result.status) + (result.http ? ' (HTTP ' + result.http + ')' : '')
}
const eastern = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric',
  hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
})
const time = value => value ? eastern.format(new Date(value)) : 'Unavailable'
const signed = n => n == null ? 'Unavailable' : (Number(n) > 0 ? '+' : '') + money(n)
const tone = n => n > 0 ? 'gain' : n < 0 ? 'loss' : ''
const benchmarks = ref(null)
const points = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const change = item => 100 * (item.price / item.previous - 1)
const observed = item => item.series ? item.observed_at : time(item.observed_at)
const sessionName = computed(() => {
  const key = props.market?.session
  if (key === 'RTH') return 'Regular market open'
  if (key === 'closed') return 'Market closed'
  return props.sessions[key] ? props.sessions[key] + ' · Regular market closed' : 'Schedule unavailable'
})
const describe = code => ({
  updated: 'Last request succeeded', subscription: 'Subscription denied',
  empty: 'No data returned', disabled: 'Disabled', invalid: 'Invalid response',
}[code] ?? props.labels[code] ?? 'Unknown')
const savedMinutes = computed(() => status.value?.saved_minutes && typeof status.value.saved_minutes === 'object' ? status.value.saved_minutes : {})
const historyMap = computed(() => status.value?.history && typeof status.value.history === 'object' ? status.value.history : {})
const total = computed(() => Object.values(savedMinutes.value).reduce((a, b) => a + (Number(b) || 0), 0))
const archive = computed(() => status.value?.recordings && typeof status.value.recordings === 'object' ? status.value.recordings.yahoo_finance : null)
const hasRecordings = computed(() => Boolean(status.value?.recordings && typeof status.value.recordings === 'object' && Object.keys(status.value.recordings).length))
const statusHeading = computed(() => {
  if (!status.value) return ''
  const stamp = time(status.value.checked_at)
  if (!failed.value) return `Backend reachable · Checked ${stamp}`
  if (props.engineTelemetry?.phase === 'degraded') return `API reachable, status degraded · Showing older snapshot from ${stamp}`
  return `Backend unreachable · Showing older snapshot from ${stamp}`
})
let clock, polling, pending
async function check() {
  if (usingSharedStatus.value) {
    emit('refresh-telemetry')
    return
  }
  if (pending) return
  pending = new AbortController()
  try {
      if (!props.technical) {
      benchmarks.value = await requestJson('/api/benchmarks', { signal: pending.signal })
      localFailed.value = false
      return
    }
    const next = await requestJson('/api/status', { signal: pending.signal })
    if (!next || typeof next !== 'object' || typeof next.snapshot !== 'string' ||
        !next.history || typeof next.history !== 'object' ||
        !next.recordings || typeof next.recordings !== 'object' ||
        !next.saved_minutes || typeof next.saved_minutes !== 'object') {
      throw new Error('Status endpoint returned an invalid payload.')
    }
    localStatus.value = next
    localFailed.value = false
  } catch {
    localFailed.value = true
    localStatus.value = null
  } finally { pending = null }
}
onMounted(() => {
  clock = setInterval(() => { now.value = Date.now() }, 1000)
  if (!usingSharedStatus.value) {
    check()
    polling = setInterval(() => { if (!document.hidden) check() }, 15000)
  }
})
onBeforeUnmount(() => { clearInterval(clock); clearInterval(polling); pending?.abort() })
</script>

<template>
  <div class="overview numeric">
    <div class="heading">
      <div><p class="eyebrow">{{ technical ? 'SYSTEM STATUS' : 'PAPER TRADING' }}</p>
        <h1>{{ technical ? 'Technical' : 'Dashboard' }}</h1></div>
      <div class="clock"><strong><i :class="{ open: market?.session === 'RTH' }"></i>{{ sessionName }}</strong>
        <small>{{ time(now) }} · US exchange schedule</small></div>
    </div>
    <p v-if="failed" role="alert">Unable to refresh this dashboard.<template v-if="statusError"> {{ statusError }}</template> <button @click="check">Retry</button></p>
    <template v-if="technical">
      <p v-if="!status && !failed">Reading service status…</p>
      <template v-if="status">
        <div class="line"><p>{{ statusHeading }}</p><button @click="check">Check again</button></div>
        <section class="panel">
          <h2>Market data</h2>
          <dl>
            <div><dt>Webull OpenAPI · snapshots</dt><dd>{{ describe(status.snapshot) }}</dd></div>
            <div v-for="(code, key) in historyMap" :key="key">
              <dt>Webull history · {{ sessions[key] }}</dt>
              <dd>{{ describe(code) }} · {{ (savedMinutes[key] || 0).toLocaleString() }} saved minutes</dd>
            </div>
            <div><dt><a :href="liveHref">AAPL chart</a></dt><dd>{{ total.toLocaleString() }} saved Webull minutes
              <small v-if="market?.observed_at">Latest price as of {{ time(market.observed_at) }}</small></dd></div>
            <div><dt>Yahoo Finance (archive)</dt><dd>{{ archive ? archive.count.toLocaleString() + ' recorded observations' : 'No local recording' }}
              <small v-if="archive">{{ time(archive.first) }} – {{ time(archive.last) }}</small></dd></div>
          </dl>
          <p>These are the backend’s latest polling results. Saved candles remain available during an outage. Use Refresh Webull on the live chart to request new data.</p>
        </section>
        <section class="panel">
          <div class="line"><h2>Webull PaperTrade</h2>
            <button :disabled="checkingPaper" @click="checkPaper">{{ checkingPaper ? 'Checking…' : 'Check PaperTrade' }}</button>
          </div>
          <p>Read-only sandbox check. Prices may be delayed or synthetic. <a :href="paperChartHref">Open PaperTrade chart</a></p>
          <p v-if="paperError" role="alert">{{ paperError }}</p>
          <dl v-if="paperResult" role="status">
            <div><dt>Sandbox accounts</dt><dd>{{ paperStatus(paperResult.accounts) }}</dd></div>
            <div><dt>AAPL minute bars</dt><dd>{{ paperStatus(paperResult.bars) }}
              <small v-if="paperResult.bars.latest">Latest sample {{ time(paperResult.bars.latest) }}</small></dd></div>
            <div><dt>Checked</dt><dd>{{ time(paperResult.checked_at) }}</dd></div>
          </dl>
        </section>
        <SchwabStatus mode="panel" />
        <section class="panel">
          <h2>Workstation</h2>
          <dl>
            <div><dt><a :href="replayHref">Replay</a> and <a :href="backtestHref">backtests</a></dt>
              <dd>{{ hasRecordings ? 'Local recordings available' : 'No recorded observations' }}</dd></div>
            <div><dt>Paper portfolios</dt><dd>{{ profile ? 'Local simulator available' : 'Waiting for workspace' }}</dd></div>
            <div><dt>Order execution</dt><dd>Local simulation or linked Webull PaperTrade sandbox</dd></div>
            <div><dt>AI decisions, vision, chat and voice</dt><dd>Live access untested here<small>This check makes no model or microphone requests.</small></dd></div>
          </dl>
        </section>
      </template>
    </template>
    <template v-else>
      <SchwabStatus mode="compact" />
      <section aria-labelledby="markets-heading" class="panel markets">
        <div class="line"><h2 id="markets-heading">Markets</h2><a :href="technicalHref">Service details</a></div>
        <p v-if="!benchmarks && !failed" role="status">Loading market prices…</p>
        <div class="market-grid">
          <article v-for="item in benchmarks" :key="item.name">
            <h3>{{ item.name }}</h3>
            <div class="reading">
              <strong>{{ item.price == null ? 'Unavailable' : item.unit === 'points' ? points.format(item.price) : money(item.price) }}</strong>
              <span v-if="item.price != null && item.previous" :class="tone(change(item))">{{ dayChange(change(item)) }}</span>
            </div>
            <MarketTrend :name="item.name" :history="item.history" />
            <small>{{ item.unit }}<template v-if="item.observed_at"> · {{ observed(item) }}</template></small>
            <small><a v-if="item.series" :href="'https://fred.stlouisfed.org/series/' + item.series">{{ item.source }}</a>
              <template v-else>{{ item.source }} · last trade</template></small>
          </article>
        </div>
        <small>Charts show up to 30 daily FRED readings. Percentages compare the latest quote with its previous close or daily reading. Daily releases can lag.</small>
      </section>
      <NewsPanel :symbol="symbol || ranked[0]?.symbol || ''" :choices="[symbol, ...ranked.map(h => h.symbol)].filter(Boolean)" />
      <section class="panel holdings" aria-labelledby="holdings-heading">
        <div class="line"><h2 id="holdings-heading">Holdings across all paper portfolios</h2>
          <a :href="liveHref">Open live chart →</a></div>
        <p v-if="!holdings">Loading holdings…</p>
        <p v-else-if="!holdings.length">No open positions.</p>
        <div v-if="ranked.length" class="table-scroll">
          <table aria-label="Combined holdings"><thead><tr><th>Stock only</th><th>Shares</th><th>Price</th><th>Total value ↓</th><th>Latest Webull price</th></tr></thead>
          <tbody><tr v-for="item in expanded ? ranked : ranked.slice(0,5)" :key="item.symbol">
          <td>
          <a :href="chartHref({ symbol: item.symbol })">{{ item.symbol }}</a></td>
          <td>{{ item.shares }} {{ item.shares === 1 ? 'share' : 'shares' }}</td>
          <td>{{ money(item.price) }}</td><td><strong>{{ money(item.total) }}</strong></td><td><small>{{ time(item.observed_at) }}</small></td>
          </tr></tbody></table>
        </div>
        <button v-if="ranked.length > 5" :aria-expanded="expanded" @click="expanded=!expanded">{{ expanded ? 'Show less' : 'Show more (' + (ranked.length-5) + ')' }}</button>
        <div class="actions"><a :href="paperChartHref">Open PaperTrade chart</a>
          <a :href="replayHref">{{ resume ? 'Return to replay' : 'Open replay' }}</a></div>
      </section>
      <div class="line"><h2>Paper portfolios</h2><a class="primary-link" :href="paperHref">Manage paper portfolios</a></div>
      <p v-if="!profile">Waiting for workspace…</p>
      <template v-else>
        <div class="books">
          <a v-for="book in portfolios" :key="book.id" class="panel book" :href="paperHref" @click="$emit('select', book.id)">
            <h2><img v-if="book.webull" class="webull-logo" src="/webull.png" alt="Webull"><template v-else>{{ book.symbol }}</template> {{ book.name }} <span>↗</span></h2>
            <div class="price">{{ money(book.value) }}</div>
            <strong v-if="book.day_change != null" :class="tone(book.day_change)">{{ book.since_import ? 'Since import' : 'Daily' }} {{ signed(book.day_change) }}
              <template v-if="book.day_change_percent != null"> ({{ dayChange(book.day_change_percent) }})</template>
            </strong>
            <strong v-else :class="tone(book.gain_loss)">Overall {{ signed(book.gain_loss) }} · {{book.tickets?.length?'Daily return unavailable for options':'Daily baseline pending'}}</strong>
            <small v-if="book.estimated">Includes imported prices or cost estimates</small>
            <div class="line"><span>{{ money(book.cash) }} cash</span><span>{{ book.positions.length > 3 ? book.positions.length + ' positions' : book.positions.map(p => p.shares + ' ' + p.symbol + (p.instrument==='OPTION'?' contracts':' shares')).join(', ') || 'No open positions' }}</span></div>
          </a>
        </div>
      </template>
    </template>
  </div>
</template>

<style scoped>
.overview { max-width: 1040px; margin: auto; }
.heading, .line, dl div { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; }
.heading { margin-bottom:22px; }
.clock { text-align:right; }
i { display:inline-block; width:9px; height:9px; background:#829188; border-radius:50%; margin-right:8px; }
i.open { background:#108354; }
.panel { padding:24px; margin-bottom:22px; }
h2 { font-size:19px; overflow-wrap:anywhere; }
h2 span { color:#62756b; font-weight:400; margin-left:8px; }
.markets { border-top:4px solid #285940; }
.market-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:20px; margin:20px 0; }
.market-grid article, .holding { border-top:1px solid #dbe5dd; padding-top:14px; }
.market-grid h3 { margin:0; font-size:16px; }
.reading { display:flex; align-items:baseline; flex-wrap:wrap; gap:8px; margin-top:8px; }
.reading strong { font-size:25px; font-weight:500; }
.holding { margin-top:14px; }
@media(max-width:820px) { .market-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }
@media(max-width:480px) { .market-grid { grid-template-columns:1fr; } }
.price { font-size:clamp(26px,4vw,36px); letter-spacing:-1px; margin:12px 0 4px; }
small, p, a, dt, dd { font-size:14px; line-height:1.5; }
small { display:block; margin-top:5px; color:#54695e; }
p { color:#52665b; }
p.eyebrow { font-size:11px; text-transform:uppercase; }
.actions { display:flex; flex-wrap:wrap; gap:15px; margin-top:18px; }
.primary { padding:12px 20px; background:#245640; color:white; text-decoration:none; border-radius:8px; font-weight:600; }
.books { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr)); gap:16px; }
.book { text-decoration:none; color:inherit; margin:0; }
.book:hover { border-color:#64907b; }
.book .line, dl div { border-top:1px solid #e4ebe5; padding-top:14px; margin-top:18px; }
.gain { color:#087247; }
.loss { color:#ab3434; }
dd { margin:0; text-align:right; }
dt { text-transform:none; }
@media(max-width:680px) { .clock, dd { text-align:left; } .panel { padding:18px; } .actions { width:100%; } dl div { align-items:flex-start; flex-direction:column; } }
</style>
