<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import CandleChart from './components/CandleChart.vue'
import ChartTimeControls from './components/ChartTimeControls.vue'
import ChartDecision from './components/ChartDecision.vue'
import DecisionVoice from './components/DecisionVoice.vue'
import IndicatorControls from './components/IndicatorControls.vue'
import PaperAutomation from './components/PaperAutomation.vue'
import PaperPortfolios from './components/PaperPortfolios.vue'
import ProfileSettings from './components/ProfileSettings.vue'
import ReplayControls from './components/ReplayControls.vue'
import Backtest from './components/Backtest.vue'
import { savedReplay } from './replaySession'
import { requestJson } from './api'
import { indicatorColor, utcDate, utcTime } from './chartData'
import { portfolioLabel } from './portfolioFormatting'
import './style.css'

const popout = new URLSearchParams(location.search).get('panel')
function openPanel(panel) {
  const url = new URL(location.href)
  url.searchParams.set('source', replay ? 'replay' : 'live')
  url.searchParams.set('panel', panel)
  sessionStorage.setItem('invest-popout', JSON.stringify({ rows: rows.value, context: replayContext.value, indicators: indicators.value, selected: selectedTime.value, interval: interval.value, range: range.value }))
  window.open(url.href, '_blank', 'popup=yes,width=1100,height=760,resizable=yes,scrollbars=yes')
}
const rows = ref([])
const crossoversExpanded = ref(false)
const candlesExpanded = ref(false)
const showSmaMarkers = ref(false)
const indicatorTypes = { sma: 'SMA', ema: 'EMA', rsi: 'RSI', macd: 'MACD', vwap: 'VWAP' }
const hiddenIndicators = ref({})
const selectedTime = ref('')
const selectionPinned = ref(false)
const loading = ref(true)
const error = ref('')
const chart = ref(null)
const chartDecision = ref(null)
const decisionBusy = ref(false)
const replayContext = ref(null)
const replayControls = ref(null)
const replayReady = ref(false)
const replayBusy = ref(false)
const automationActive = ref(false)
const automationBusy = ref(false)
const smaWindows = ref({ short: 2, long: 3 })
const mode = new URLSearchParams(location.search).get('source')
const restored = savedReplay()
const replay = mode === 'replay' || (!mode && Boolean(restored))
const backtest = mode === 'backtest'
const chartTab = ref(!mode)
function syncTab() {
  chartTab.value = !new URLSearchParams(location.search).has('source')
}
function switchReplayTab(event) {
  if (!replay || popout || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
  event.preventDefault()
  history.pushState(null, '', event.currentTarget.href)
  syncTab()
  document.querySelector(chartTab.value ? '.chart-panel' : '.replay-controls')?.scrollIntoView({ block: 'nearest' })
}
const paper = mode === 'paper'
const profilePage = mode === 'profile'
const voice = mode === 'voice'
const symbol = 'AAPL'
const workspace = ref(null)
const workspaceError = ref('')
const profileId = ref(localStorage.getItem('invest-workspace-profile'))
const portfolioId = ref(null)
const profile = computed(() => workspace.value?.profiles.find(item => item.id === profileId.value))
const portfolios = computed(() => workspace.value?.portfolios.filter(item => item.profile_id === profileId.value) ?? [])
const portfolio = computed(() => portfolios.value.find(item => item.id === portfolioId.value))
const portfolioLocked = computed(() => automationActive.value || automationBusy.value || decisionBusy.value)
let workspaceRead, workspacePolling
const intervals = { '1m': '1 minute', '5m': '5 minutes', '15m': '15 minutes', '1h': '1 hour', '1d': 'Daily' }
const interval = ref(replay && restored?.selection?.interval in intervals ? restored.selection.interval : '1m')
const ranges = {
  '1H': { label: 'Last hour', seconds: 3600, interval: '1m' },
  '1D': { label: 'Last day', seconds: 86400, interval: '5m' },
  '5D': { label: 'Last five days', seconds: 5 * 86400, interval: '15m' },
  '1M': { label: 'Last 30 days', seconds: 30 * 86400, interval: '1h' },
  All: { label: 'All loaded candles', seconds: null },
}
const range = ref('1H')
const intervalLocked = computed(() => (replay && Boolean(popout)) ||
  replayBusy.value || automationActive.value || automationBusy.value)
const source = ref('Webull')
const sourceTime = ref(null)
const now = ref(Date.now())
const feedStatus = ref('connecting')
const socketStatus = ref('Connecting')
const indicators = ref({ series: [], crossovers: [] })
const availableIndicators = computed(() => new Set(indicators.value.series.map(item => item.type)))
const chartIndicators = computed(() => ({
  ...indicators.value, series: indicators.value.series.filter(item => !hiddenIndicators.value[item.type]),
}))
const feedLabels = {
  connecting: 'Connecting to Webull',
  waiting: 'Waiting for a price',
  live: 'Polling Webull snapshots',
  unconfigured: 'Set Webull credentials in the backend',
  unauthorized: 'Webull authentication failed. Check credentials and token.',
  token: 'Verify the Webull OpenAPI token in the Webull app.',
  forbidden: 'Check Webull OpenAPI market data permissions',
  subscription: 'Webull reports no US stock snapshot subscription for this OpenAPI key',
  limited: 'Webull rate limit reached · retrying',
  empty: 'No Webull snapshot available',
  invalid: 'Webull snapshot unavailable or invalid',
  unavailable: 'Webull unavailable · retrying',
  disconnected: 'Upstream disconnected · retrying',
  disabled: 'Feed disabled',
}
let socket, retry, clock
const selected = computed(() => rows.value.find((row) => row.timestamp === selectedTime.value))
const latest = computed(() => rows.value.at(-1))
const selectedIndicators = computed(() => {
  const index = rows.value.indexOf(selected.value)
  return indicators.value.series.map(item => {
    const point = item.points[index]
    return { id: item.id, name: item.name, point: point?.timestamp === selectedTime.value ? point : null }
  })
})
const sourceAge = computed(() => {
  if (sourceTime.value === null) return 'No observations'
  const seconds = Math.max(0, Math.floor((now.value - sourceTime.value) / 1000))
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.floor(seconds / 60)
  return minutes < 60 ? `${minutes}m ago` : `${Math.floor(minutes / 60)}h ${minutes % 60}m ago`
})
const price = (value) => value.toFixed(2)
const count = (value) => value === null ? 'Unknown' : value.toLocaleString('en-US')

function setRows(nextRows) {
  const followLatest = !selectionPinned.value && selectedTime.value === latest.value?.timestamp
  rows.value = nextRows
  if (!selected.value) selectionPinned.value = false
  if (followLatest || !selected.value) selectedTime.value = latest.value?.timestamp ?? ''
}

function selectCandle(timestamp) {
  selectionPinned.value = true
  selectedTime.value = timestamp
}

function connect(clearHistory = false) {
  clearTimeout(retry)
  socket?.close()
  if (clearHistory) setRows([])
  loading.value = !rows.value.length
  error.value = ''
  socketStatus.value = 'Connecting'
  const url = new URL('/api/candles/live', location.href)
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  url.search = new URLSearchParams({ symbol, interval: interval.value })
  const connection = new WebSocket(url)
  socket = connection
  connection.onopen = () => {
    if (socket === connection) socketStatus.value = 'Connected'
  }
  connection.onmessage = ({ data }) => {
    if (socket !== connection) return
    const message = JSON.parse(data)
    if (message.symbol !== symbol || message.interval !== interval.value) return
    source.value = message.source
    feedStatus.value = message.feed_status
    sourceTime.value = message.latest_source_ms
    if (message.type === 'snapshot' || message.candles.length || message.removed.length) {
      const merged = new Map(message.type === 'snapshot' ? [] : rows.value.map((row) => [row.timestamp, row]))
      for (const timestamp of message.removed) merged.delete(timestamp)
      for (const { candle, ...status } of message.candles) merged.set(candle.timestamp, { ...candle, ...status })
      setRows([...merged.values()].sort((a, b) => a.timestamp.localeCompare(b.timestamp)))
    }
    loading.value = false
    error.value = ''
  }
  connection.onclose = () => {
    if (socket !== connection) return
    socketStatus.value = 'Disconnected · retrying'
    loading.value = false
    if (!rows.value.length) error.value = 'The dashboard lost its connection to FastAPI.'
    retry = setTimeout(connect, 3000)
  }
}

function loadHistory() {
  connect()
}

function changeInterval(next) {
  if (intervalLocked.value || interval.value === next) return
  interval.value = next
  if (!replay) connect(true)
}

function changeRange(next) {
  const sameRange = range.value === next
  range.value = next
  const suggested = ranges[next].interval
  if (suggested) changeInterval(suggested)
  if (sameRange) chart.value?.resetView()
}

function rangeStart(timestamp) {
  const visibleFrom = chart.value?.visibleRange()?.from
  const visibleStart = Number.isFinite(visibleFrom) ? new Date(visibleFrom * 1000).toISOString() : null
  return visibleStart && Date.parse(visibleStart) <= Date.parse(timestamp)
    ? visibleStart
    : rows.value.filter((row) => row.timestamp <= timestamp).slice(-60)[0]?.timestamp
}

function selectPortfolio(id) {
  if (portfolioLocked.value || !portfolios.value.some(item => item.id === id)) return
  portfolioId.value = id
  localStorage.setItem(`invest-workspace-portfolio-${profileId.value}`, id)
}

function selectProfile(id) {
  if (portfolioLocked.value || !workspace.value?.profiles.some(item => item.id === id)) return
  profileId.value = id
  localStorage.setItem('invest-workspace-profile', id)
  const preferred = localStorage.getItem(`invest-workspace-portfolio-${id}`)
  const next = portfolios.value.find(item => item.id === preferred) ?? portfolios.value[0]
  if (next) selectPortfolio(next.id)
}

async function refreshWorkspace({ profile: nextProfile, portfolio: nextPortfolio } = {}) {
  workspaceRead?.abort()
  const pending = new AbortController()
  workspaceRead = pending
  try {
    const next = await requestJson('/api/workspace', { signal: pending.signal })
    if (pending.signal.aborted) return
    workspace.value = next
    workspaceError.value = ''
    if (nextProfile || !profile.value) selectProfile(nextProfile ?? next.default_profile_id)
    else if (!portfolio.value) selectProfile(profileId.value)
    if (nextPortfolio) selectPortfolio(nextPortfolio)
  } catch (cause) {
    if (!pending.signal.aborted) workspaceError.value = cause.message
  } finally {
    if (workspaceRead === pending) workspaceRead = undefined
  }
}

function askAboutChart() {
  if (!selected.value?.ended || (replay ? !replayContext.value : !portfolio.value)) return
  const { symbol: replaySymbol, start, cursor, through_id, book: replayBook } = replayContext.value ?? {}
  chartDecision.value.ask({
    symbol: replaySymbol ?? symbol, interval: interval.value, timestamp: selectedTime.value,
    range_start: rangeStart(selectedTime.value), ...smaWindows.value,
    ...(replay ? { replay: { start, cursor, through_id, book: replayBook } } : { book: portfolioId.value }),
  })
}

onMounted(() => {
  window.addEventListener('popstate', syncTab)
  refreshWorkspace()
  if (!replay && !profilePage && !voice && !backtest && !popout) {
    workspacePolling = setInterval(() => {
      if (!document.hidden && !workspaceRead) refreshWorkspace()
    }, 5000)
  }
  if (popout) {
    const saved = JSON.parse(sessionStorage.getItem('invest-popout') || '{}')
    if (saved.range in ranges) range.value = saved.range
    if (saved.interval in intervals) interval.value = saved.interval
    if (replay) {
      rows.value = saved.rows || []
      replayContext.value = saved.context || null
      indicators.value = saved.indicators || { series: [], crossovers: [] }
      selectedTime.value = saved.selected || ''
      loading.value = false
      return
    }
  }
  if (replay || paper || voice || profilePage || backtest) {
    loading.value = false
    return
  }
  loadHistory()
  clock = setInterval(() => { now.value = Date.now() }, 1000)
})
onBeforeUnmount(() => {
  window.removeEventListener('popstate', syncTab)
  clearTimeout(retry)
  clearInterval(clock)
  clearInterval(workspacePolling)
  workspaceRead?.abort()
  const connection = socket
  socket = undefined
  connection?.close()
})
</script>

<template>
  <header class="app-header">
    <a class="brand" href="/" aria-label="Project 4 Invest home"><span class="brand-mark">I↗</span> Project 4 <strong>Invest</strong></a>
    <nav aria-label="Workspace">
      <a href="/" @click="switchReplayTab" :aria-current="chartTab ? 'page' : undefined">Chart</a>
      <a href="/?source=live" :aria-current="mode === 'live' ? 'page' : undefined">Live chart</a>
      <a href="/?source=replay" @click="switchReplayTab" :aria-current="replay && !chartTab ? 'page' : undefined">Replay</a>
      <a href="/?source=backtest" :aria-current="backtest ? 'page' : undefined">Backtest</a>
      <a href="/?source=paper" :aria-current="paper ? 'page' : undefined">Paper portfolios</a>
      <a href="/?source=voice" :aria-current="voice ? 'page' : undefined">Chat &amp; voice</a>
      <a class="profile-button" href="/?source=profile" aria-label="Profile"
         :aria-current="profilePage ? 'page' : undefined">
        <span class="profile-avatar" aria-hidden="true">{{ profile?.avatar || '👤' }}</span>
        <span>{{ profile?.name ?? 'Profile' }}</span>
      </a>
    </nav>
  </header>
  <main v-if="voice"><DecisionVoice /></main>
  <main v-else-if="backtest"><Backtest /></main>
  <main v-else-if="profilePage || paper">
    <ProfileSettings v-if="profilePage && profile" :profile="profile" :profiles="workspace.profiles"
                     @select="selectProfile" @changed="refreshWorkspace({ profile: $event })" />
    <PaperPortfolios v-if="paper && profile && portfolio" :key="profile.id" :profile="profile"
                     :portfolio="portfolio" :portfolios="portfolios" @select="selectPortfolio"
                     @changed="refreshWorkspace({ portfolio: $event })" @ordered="refreshWorkspace()" />
    <p v-if="workspaceError" role="alert">{{ workspaceError }} <button @click="refreshWorkspace()">Retry</button></p>
    <p v-else-if="!profile || (paper && !portfolio)" role="status">Loading workspace…</p>
  </main>
  <main v-else :class="popout ? `popout popout-${popout}` : ''">
    <div class="page-heading">
      <div><p class="eyebrow">MARKET RESEARCH</p><h1>{{ replay ? 'Replay' : 'Price & volume' }}</h1></div>
      <label v-if="!replay && !popout && portfolio" class="book-picker portfolio-picker">
        Paper portfolio
        <select :value="portfolio.id" :disabled="portfolioLocked" @change="selectPortfolio($event.target.value)">
          <option v-for="item in portfolios" :key="item.id" :value="item.id">{{ portfolioLabel(item) }}</option>
        </select>
      </label>
      <p v-else-if="!replay && !popout && workspaceError" role="alert">
        {{ workspaceError }} <button @click="refreshWorkspace()">Retry</button>
      </p>
    </div>
    <ChartTimeControls v-if="!popout && !rows.length" class="panel chart-time-standalone"
                       position="above" :presets="ranges" :range="range" :intervals="intervals"
                       :interval="interval" :interval-locked="intervalLocked"
                       @range="changeRange" @interval="changeInterval" />
    <ReplayControls v-if="replay && !popout" ref="replayControls" :interval="interval"
                    :automation-active="automationActive" :automation-busy="automationBusy"
                    @frame="setRows($event.map(({ candle, ...status }) => ({ ...candle, ...status })))"
                    @context="replayContext = $event" @ready="replayReady = $event" @busy="replayBusy = $event" />
    <section v-if="loading" class="notice" role="status">Loading candles…</section>
    <section v-else-if="error" class="notice error" role="alert"><h2>Unable to load history</h2><p>{{ error }}</p><button @click="loadHistory">Retry</button></section>
    <section v-else-if="!rows.length && !replay" class="notice" role="status"><h2>No candles available</h2><p>{{ feedLabels[feedStatus] }}. Open Replay for saved recordings.</p><button @click="loadHistory">Reload history</button></section>
    <template v-else-if="rows.length">
      <div class="analysis-grid">
        <section v-if="!popout || popout === 'chart'" class="panel chart-panel" aria-label="Price chart">
          <div class="panel-heading">
            <p v-if="replay && replayContext?.end" class="replay-range">
              Replay of <time :datetime="replayContext.start">{{ utcDate(replayContext.start) }}</time>
              – <time :datetime="replayContext.end">{{ utcDate(replayContext.end) }}</time> UTC
              <span v-if="!latest.ended"> · Latest candle forming</span>
            </p>
            <p v-else-if="!latest.ended">Latest candle forming</p>
            <div class="chart-actions"><span class="interval">{{ intervals[interval] }} · UTC</span><button class="quiet" aria-label="Pop out chart" title="Pop out chart" @click="openPanel('chart')">↗</button><button class="quiet" @click="chart?.resetView()">Reset view</button></div>
          </div>
          <ChartTimeControls position="above" :presets="ranges" :range="range" :intervals="intervals"
                             :interval="interval" :interval-locked="intervalLocked"
                             @range="changeRange" @interval="changeInterval">
            <details class="chart-indicators">
              <summary>Indicators</summary>
              <div class="chart-indicator-options" role="group" aria-label="Indicator visibility">
                <button v-for="(label, type) in indicatorTypes" :key="type" type="button"
                        :disabled="!availableIndicators.has(type)"
                        :title="availableIndicators.has(type) ? label : 'Add ' + label + ' in the Indicators panel'"
                        :aria-pressed="availableIndicators.has(type) && !hiddenIndicators[type]"
                        @click="hiddenIndicators[type] = !hiddenIndicators[type]">{{ label }}</button>
                <button type="button" class="marker-toggle" :aria-pressed="showSmaMarkers"
                        @click="showSmaMarkers = !showSmaMarkers">{{ showSmaMarkers ? 'Hide SMA markers' : 'Show SMA markers' }}</button>
              </div>
              <p>Add indicators in the Indicators panel to enable their chart toggles.</p>
            </details>
          </ChartTimeControls>
          <CandleChart ref="chart" :rows="rows" :selected="selectedTime" :indicators="chartIndicators"
                       :show-sma-markers="showSmaMarkers" :lookback="ranges[range].seconds"
                       @select="selectCandle" @hover="!selectionPinned && (selectedTime = $event)" />
          <ChartTimeControls position="below" :presets="ranges" :range="range" :intervals="intervals"
                             :interval="interval" :interval-locked="intervalLocked"
                             @range="changeRange" @interval="changeInterval" />
          <div class="chart-footer"><span>Hover or select a candle to inspect its values.</span><span class="legend"><i class="up"></i> Up <i class="down"></i> Down</span></div>
          <div v-if="indicators.series.length" class="indicator-legend">
            <template v-for="item in chartIndicators.series" :key="item.id">
              <span v-if="item.type !== 'range'" :style="{ color: indicatorColor(item) }">
                {{ item.name }}{{ item.type === 'rsi' ? ' (0–100)' : item.type === 'vwap' ? ' (observed volume)' : '' }}
              </span>
            </template>
            <button :aria-expanded="crossoversExpanded" aria-controls="crossover-list" @click="crossoversExpanded = !crossoversExpanded">
              {{ crossoversExpanded ? 'Show fewer crossovers' : 'Show more crossovers' }} ({{ indicators.crossovers.length }})
            </button>
            <div v-if="crossoversExpanded" id="crossover-list" class="crossover-list">
            <button v-for="signal in indicators.crossovers" :key="signal.timestamp" class="quiet"
                    @click="selectCandle(signal.timestamp)">
              {{ signal.direction === 'up' ? 'SMA crossed up' : 'SMA crossed down' }} · {{ utcDate(signal.timestamp) }} {{ utcTime(signal.timestamp) }} UTC
            </button>
            <p v-if="!indicators.crossovers.length" class="muted">No crossovers in this chart.</p>
            </div>
          </div>
        </section>
        <aside v-if="selected && (!popout || popout === 'inspector')" class="panel inspector" aria-labelledby="inspector-title">
          <button class="quiet" @click="openPanel('inspector')">Pop out inspector ↗</button><p class="eyebrow">CANDLE INSPECTOR</p><h2 id="inspector-title">{{ utcDate(selected.timestamp) }}</h2>
          <label for="candle-time">Candle start · UTC</label>
          <select id="candle-time" v-model="selectedTime" @change="selectionPinned = true"><option v-for="row in rows" :key="row.timestamp" :value="row.timestamp">{{ utcDate(row.timestamp) }} · {{ utcTime(row.timestamp) }} UTC</option></select>
          <dl class="price-grid"><div v-for="field in ['open', 'high', 'low', 'close']" :key="field"><dt>{{ field }}</dt><dd :data-testid="`selected-${field}`">{{ price(selected[field]) }}</dd></div></dl>
          <div class="volume-detail"><span class="label">Candle volume</span><strong data-testid="selected-volume">{{ count(selected.volume) }} <small v-if="selected.volume !== null">shares</small></strong></div>
          <p class="inspector-note">{{ selected.ended ? 'Interval ended' : 'Forming' }} · {{ selected.observed_minutes }} of {{ selected.expected_minutes }} minutes observed</p>
          <button :disabled="decisionBusy || !selected.ended || (replay ? !replayContext : !portfolio)"
                  aria-controls="chart-decision" @click="askAboutChart"><span class="ai-star" role="img" aria-label="AI-powered" title="AI-powered"></span> Ask about chart</button>
          <dl v-if="selectedIndicators.length" class="indicator-values">
            <div v-for="item in selectedIndicators" :key="item.id">
              <dt>{{ item.name }}</dt><dd>{{ item.point?.value == null ? 'Unavailable' : price(item.point.value) }}<small v-if="item.point?.partial"> · partial session</small></dd>
            </div>
          </dl>
        </aside>
      </div>
      <section class="panel data-panel" aria-labelledby="data-title">
        <div class="panel-heading"><h2 id="data-title">Candle data · {{ rows.length }} candles</h2><div class="chart-actions"><button :aria-expanded="candlesExpanded" aria-controls="candle-data" @click="candlesExpanded = !candlesExpanded">{{ candlesExpanded ? 'Show fewer candles' : 'Show more candles' }}</button><button v-if="!replay" class="quiet" @click="loadHistory">Refresh data</button></div></div>
        <div v-if="candlesExpanded" id="candle-data" class="table-scroll"><table><thead><tr><th scope="col">Start (UTC)</th><th scope="col">Open</th><th scope="col">High</th><th scope="col">Low</th><th scope="col">Close</th><th scope="col">Volume (shares)</th></tr></thead><tbody><tr v-for="row in rows" :key="row.timestamp" :class="{ selected: selectedTime === row.timestamp }"><th scope="row"><button class="time-button" :aria-pressed="selectedTime === row.timestamp" @click="selectCandle(row.timestamp)">{{ utcDate(row.timestamp) }} · {{ utcTime(row.timestamp) }}</button></th><td>{{ price(row.open) }}</td><td>{{ price(row.high) }}</td><td>{{ price(row.low) }}</td><td>{{ price(row.close) }}</td><td>{{ count(row.volume) }}</td></tr></tbody></table></div>
      </section>
    </template>
    <div v-if="replay && !popout" id="replay-ledger"></div>
    <PaperAutomation v-if="!popout && (replay || portfolio)" :key="replay ? 'replay' : portfolio.id"
                     :rows="rows" :symbol="replayContext?.symbol ?? symbol" :interval="interval"
                     :book="portfolio?.id" :portfolio-name="portfolio?.name"
                     :windows="smaWindows" :replay="replay" :replay-context="replayContext"
                     :replay-ready="replayReady" :range-start="rangeStart"
                     @active="automationActive = $event" @busy="automationBusy = $event"
                     @account-ready="replayControls?.enablePaperAccount()" />
    <IndicatorControls :rows="rows" :interval="interval" :lock-windows="automationActive || automationBusy"
                       @result="indicators = $event" @windows="smaWindows = $event" />
    <section v-if="!replay" class="summary-grid" aria-label="Market feed">
      <div class="summary-card"><button class="quiet" @click="openPanel('quote')">Pop out quote ↗</button><span class="label">Instrument</span><strong>{{ symbol }}</strong><span class="muted">{{ intervals[interval] }} · {{ source }}</span></div>
      <div class="summary-card"><span class="label">Latest source observation</span><strong class="numeric">{{ sourceAge }}</strong><span v-if="sourceTime !== null" class="muted">{{ new Date(sourceTime).toISOString() }}</span></div>
      <div class="summary-card"><span class="label">Upstream feed</span><strong role="status">{{ socketStatus === 'Connected' ? feedLabels[feedStatus] : 'Status unavailable' }}</strong><span class="muted">Dashboard socket · {{ socketStatus }}</span></div>
    </section>
    <ChartDecision :key="replay ? 'replay-decision' : portfolio?.id" ref="chartDecision" @busy="decisionBusy = $event" />
    <footer class="attribution">TradingView Lightweight Charts™<br>Copyright (с) 2025 TradingView, Inc. <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">TradingView</a> · <a href="https://tradingview.github.io/lightweight-charts/docs" target="_blank" rel="noopener noreferrer">Chart documentation</a></footer>
  </main>
</template>

<style>
.chart-panel .panel-heading { justify-content: flex-end; padding-block: 10px; }
.chart-panel .panel-heading p { margin: 0 auto 0 0; }
.chart-panel .panel-heading .replay-range {
  padding: 6px 9px;
  border: 1px solid #e1cb91;
  border-radius: 6px;
  background: #fff5d8;
  color: #614519;
  font-weight: 700;
}
.chart-indicators { position: relative; }
.chart-indicators[open] { flex: 1 1 auto; }
.chart-indicators summary { cursor: pointer; font-weight: 600; padding: 6px; }
.chart-indicator-options { display: flex; flex-wrap: wrap; gap: 5px; }
.chart-indicator-options button { padding: 5px 8px; }
.chart-indicator-options button[aria-pressed="true"] { background: #d7eadd; border-color: #84ad98; }
.chart-indicator-options button:disabled { opacity: .5; cursor: default; }
.chart-indicators p { margin: 6px 0 0; font-size: .75rem; }
.chart-time-standalone { margin-bottom: 16px; }
.crossover-list { width: 100%; max-height: 240px; overflow: auto; display: flex; flex-wrap: wrap; gap: 8px; }
#candle-data { max-height: 360px; overflow: auto; }
body:has(.popout) .app-header { display: none; }
.popout > :not(.analysis-grid, .summary-grid, .chart-decision-active, .capture-render) { display: none !important; }
.popout .analysis-grid { grid-template-columns: 1fr; }
.popout-chart .summary-grid, .popout-chart .inspector { display: none !important; }
.popout-inspector .summary-grid, .popout-inspector .chart-panel { display: none !important; }
.popout-quote .analysis-grid { display: none !important; }
.popout-chart .chart-canvas { height: calc(100vh - 250px); min-height: 360px; }
</style>
