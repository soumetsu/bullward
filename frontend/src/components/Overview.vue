<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { postJson, requestJson } from '../api'
import { dayChange, money } from '../portfolioFormatting'

const props = defineProps({
  technical: Boolean, market: Object, profile: Object, portfolios: Array,
  sessions: Object, labels: Object, resume: Boolean,
})
defineEmits(['select'])
const now = ref(Date.now())
const status = ref(null)
const failed = ref(false)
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
const quoteChange = computed(() => props.market?.previous && props.market.price != null
  ? props.market.price - props.market.previous : null)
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
const total = computed(() => Object.values(status.value?.saved_minutes ?? {}).reduce((a,b) => a+b, 0))
const archive = computed(() => status.value?.recordings.yahoo_finance)
let clock, polling, pending
async function check() {
  if (pending) return
  pending = new AbortController()
  try {
    status.value = await requestJson('/api/status', { signal: pending.signal })
    failed.value = false
  } catch {
    failed.value = true
    status.value = null
  } finally { pending = null }
}
onMounted(() => {
  check()
  clock = setInterval(() => { now.value = Date.now() }, 1000)
  polling = setInterval(() => { if (!document.hidden) check() }, 15000)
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
    <p v-if="failed" role="alert">Service status unavailable. <button @click="check">Retry</button></p>
    <template v-if="technical">
      <p v-if="!status && !failed">Reading service status…</p>
      <template v-if="status">
        <div class="line"><p>Backend reachable · Checked {{ time(status.checked_at) }}</p><button @click="check">Check again</button></div>
        <section class="panel">
          <h2>Market data</h2>
          <dl>
            <div><dt>Webull OpenAPI · snapshots</dt><dd>{{ describe(status.snapshot) }}</dd></div>
            <div v-for="(code, key) in status.history" :key="key">
              <dt>Webull history · {{ sessions[key] }}</dt>
              <dd>{{ describe(code) }} · {{ (status.saved_minutes[key] || 0).toLocaleString() }} saved minutes</dd>
            </div>
            <div><dt><a href="/?source=live">AAPL chart</a></dt><dd>{{ total.toLocaleString() }} saved Webull minutes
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
          <p>Read-only sandbox check. Prices may be delayed or synthetic. <a href="/?source=live&feed=paper">Open PaperTrade chart</a></p>
          <p v-if="paperError" role="alert">{{ paperError }}</p>
          <dl v-if="paperResult" role="status">
            <div><dt>Sandbox accounts</dt><dd>{{ paperStatus(paperResult.accounts) }}</dd></div>
            <div><dt>AAPL minute bars</dt><dd>{{ paperStatus(paperResult.bars) }}
              <small v-if="paperResult.bars.latest">Latest sample {{ time(paperResult.bars.latest) }}</small></dd></div>
            <div><dt>Checked</dt><dd>{{ time(paperResult.checked_at) }}</dd></div>
          </dl>
        </section>
        <section class="panel">
          <h2>Workstation</h2>
          <dl>
            <div><dt><a href="/?source=replay">Replay</a> and <a href="/?source=backtest">backtests</a></dt>
              <dd>{{ Object.keys(status.recordings).length ? 'Local recordings available' : 'No recorded observations' }}</dd></div>
            <div><dt>Paper portfolios</dt><dd>{{ profile ? 'Local simulator available' : 'Waiting for workspace' }}</dd></div>
            <div><dt>Order execution</dt><dd>Local simulation only · No broker orders</dd></div>
            <div><dt>AI decisions, vision, chat and voice</dt><dd>Live access untested here<small>This check makes no model or microphone requests.</small></dd></div>
          </dl>
        </section>
      </template>
    </template>
    <template v-else>
      <section class="panel quote">
        <div><p class="eyebrow">WEBULL · {{ sessions[market?.price_session] || 'STOCK' }}</p>
          <h2>AAPL <span>Apple Inc.</span></h2>
          <div class="price">{{ money(market?.price) }}</div>
          <strong v-if="quoteChange != null" :class="tone(quoteChange)">
            {{ signed(quoteChange) }} ({{ dayChange(100 * quoteChange / market.previous) }})
          </strong>
          <small v-if="market?.previous">Compared with {{ money(market.previous) }} at {{ time(market.previous_at) }}</small>
          <small v-else>Previous regular-session price unavailable</small>
          <p v-if="market?.observed_at">Last known {{ market.kind }} · {{ time(market.observed_at) }}</p>
          <p v-else>No Webull price available yet.</p>
          <a href="/?source=technical">{{ status?.snapshot === 'live' ? 'Snapshot polling active' : 'Live snapshots unconfirmed' }} · Service details</a>
        </div>
        <div class="actions"><a class="primary" href="/?source=live">Open live chart →</a>
          <a href="/?source=live&feed=paper">Open PaperTrade chart</a>
          <a href="/?source=replay">{{ resume ? 'Return to replay' : 'Open replay' }}</a></div>
      </section>
      <div class="line"><h2>Paper portfolios</h2><a class="primary-link" href="/?source=paper">Manage paper portfolios</a></div>
      <p v-if="!profile">Waiting for workspace…</p>
      <template v-else>
        <p>{{ profile.name }} · Simulated balances in USD. Changes use the latest available trading day. Flat portfolios show zero.</p>
        <div class="books">
          <a v-for="book in portfolios" :key="book.id" class="panel book" href="/?source=paper" @click="$emit('select', book.id)">
            <h2>{{ book.symbol }} {{ book.name }} <span>↗</span></h2>
            <div class="price">{{ money(book.value) }}</div>
            <strong :class="tone(book.day_change)">{{ signed(book.day_change) }}
              <template v-if="book.day_change_percent != null"> ({{ dayChange(book.day_change_percent) }})</template>
            </strong>
            <small v-if="book.shares && !market?.price">Estimated at cost · Market price unavailable</small>
            <div class="line"><span>{{ money(book.cash) }} cash</span><span>{{ book.shares }} AAPL shares</span></div>
          </a>
        </div>
      </template>
    </template>
  </div>
</template>

<style scoped>
.overview { max-width: 1040px; margin: auto; }
.heading, .line, .quote, dl div { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; }
.heading { margin-bottom:22px; }
.clock { text-align:right; }
i { display:inline-block; width:9px; height:9px; background:#829188; border-radius:50%; margin-right:8px; }
i.open { background:#108354; }
.panel { padding:24px; margin-bottom:22px; }
h2 { font-size:19px; overflow-wrap:anywhere; }
h2 span { color:#62756b; font-weight:400; margin-left:8px; }
.quote { border-top:4px solid #285940; }
.price { font-size:clamp(26px,4vw,36px); letter-spacing:-1px; margin:12px 0 4px; }
small, p, a, dt, dd { font-size:14px; line-height:1.5; }
small { display:block; margin-top:5px; color:#54695e; }
p { color:#52665b; }
p.eyebrow { font-size:11px; text-transform:uppercase; }
.actions { display:grid; gap:15px; text-align:center; }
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
