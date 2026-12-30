<script setup>
import AutomationBadge from './AutomationBadge.vue'
import ComparePanel from './ComparePanel.vue'
import DashboardAutomation from './DashboardAutomation.vue'
import { accountKind, automationCounts, recommendedInvestingMode } from '../accounts.js'
import NewsPanel from './NewsPanel.vue'
import SchwabStatus from './SchwabStatus.vue'
import StockIcon from './StockIcon.vue'
import TickerTextarea from './TickerTextarea.vue'
import WatchlistMovers from './WatchlistMovers.vue'
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { dayChange, money } from '../portfolioFormatting'
import { DEFAULT_SYMBOL, chartHref, routeHref } from '../routes'
import {
  DASHBOARD_MARKET_LIMIT, defaultMarketKeys, normalizeMarketKeys, parseMarketKey,
  parseStockDraft, portfolioMarketKey, stockMarketKey,
} from '../dashboardMarkets'
import { marketClock, marketDays } from '../marketDays'

const props = defineProps({
  technical: Boolean, market: Object, profile: Object, portfolios: Array, holdings: Array,
  sessions: Object, labels: Object, resume: Boolean, engineTelemetry: Object, symbol: String,
  currentPortfolioId: String,
  // Account onboarding tickers; used as market cards only until this browser saves its own card selection.
  preferredSymbols: { type: Array, default: null },
  preferences: { type: Object, default: null },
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
const labHref = routeHref('lab')
const technicalHref = routeHref('technical')
const multiAssetRoute = ac => routeHref(ac === 'fixed_income' ? 'fixed-income' : ac)
const maOverview = ref(null)
const maFeeds = ref([])
let maTicket = 0
async function refreshMultiAsset() {
  const ticket = ++maTicket
  try {
    if (props.technical) {
      const res = await requestJson('/api/markets/feeds/health')
      if (ticket !== maTicket) return
      maFeeds.value = Array.isArray(res.feeds) ? res.feeds : Object.entries(res.feeds || {}).map(([venue, info]) => ({ venue, ...info }))
    } else if (props.profile?.id) {
      const pid = props.profile.id
      const data = await requestJson('/api/markets/overview?profile_id=' + encodeURIComponent(pid))
      if (ticket !== maTicket || pid !== props.profile?.id) return
      maOverview.value = data
    }
  } catch { /* Non-blocking rollup; keep equities dashboard responsive. */ }
}
const paperHref = routeHref('paper')
const automationHref = routeHref('automation')
const guidedHref = routeHref('guided')
const investingRecommendation = computed(() => recommendedInvestingMode(props.preferences))
const guidedDefault = computed(() => investingRecommendation.value?.mode === 'guided')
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
const MARKET_PREF_KEY = 'bullward-dashboard-markets-v1'
const MARKET_NAMES = { SPY: 'S&P 500 ETF', QQQ: 'Nasdaq 100 ETF', DIA: 'Dow Jones ETF', USO: 'Oil ETF', IBIT: 'Bitcoin ETF' }
function savedMarketKeys() {
  try { return normalizeMarketKeys(JSON.parse(localStorage.getItem(MARKET_PREF_KEY))) }
  catch { return defaultMarketKeys() }
}
const marketKeys = ref(savedMarketKeys())
const customMarkets = () => { try { return localStorage.getItem(MARKET_PREF_KEY) !== null } catch { return true } }
watch(() => props.preferredSymbols?.join(','), joined => {
  if (joined && !customMarkets()) marketKeys.value = normalizeMarketKeys(props.preferredSymbols.map(stockMarketKey))
}, { immediate: true })
const marketDraft = ref([])
const stockDraft = ref('')
const editingMarkets = ref(false)
const marketQuotes = ref([])
const marketFailed = ref(false)
const marketLoaded = ref(false)
const stockSymbols = computed(() => marketKeys.value.map(parseMarketKey).filter(item => item?.type === 'stock').map(item => item.id))
const quoteMap = computed(() => Object.fromEntries(marketQuotes.value.map(item => [item.symbol, item])))
const bookMap = computed(() => Object.fromEntries((props.portfolios ?? []).map(book => [book.id, book])))
const marketCards = computed(() => marketKeys.value.map(parseMarketKey).filter(Boolean).map(item => {
  if (item.type === 'stock') {
    const quote = quoteMap.value[item.id]
    const missing = marketLoaded.value && !marketFailed.value && !quote
    return { ...item, key: stockMarketKey(item.id), name: MARKET_NAMES[item.id] || item.id,
      symbol: item.id, value: quote?.last, amount: quote?.change, percent: quote?.percent,
      missing,
      source: quote?.source === 'schwab' ? 'Schwab' : quote?.source === 'webull' ? 'Webull' : missing ? 'Ticker quote unavailable' : 'Quote pending',
      observed_at: quote?.time, delayed: quote?.delayed, href: chartHref({ symbol: item.id }) }
  }
  const book = bookMap.value[item.id]
  if (!book) return null
  return { ...item, key: portfolioMarketKey(item.id), name: book.name, symbol: book.symbol, automation: book.automation, webull: Boolean(book.webull),
    value: book.value, amount: book.day_change, percent: book.day_change_percent,
    source: book.webull ? 'Webull paper portfolio' : 'Local paper portfolio', observed_at: book.synced, href: paperHref }
}).filter(Boolean))
const draftFull = computed(() => marketDraft.value.length >= DASHBOARD_MARKET_LIMIT)
function beginMarketEdit() { marketDraft.value = [...marketKeys.value]; stockDraft.value = ''; editingMarkets.value = true }
function addDraftStocks() {
  for (const symbol of parseStockDraft(stockDraft.value)) {
    const key = stockMarketKey(symbol)
    if (!marketDraft.value.includes(key) && marketDraft.value.length < DASHBOARD_MARKET_LIMIT) marketDraft.value.push(key)
  }
  stockDraft.value = ''
}
function toggleDraftPortfolio(id) {
  const key = portfolioMarketKey(id), index = marketDraft.value.indexOf(key)
  if (index >= 0) marketDraft.value.splice(index, 1)
  else if (!draftFull.value) marketDraft.value.push(key)
}
function saveMarketEdit() {
  if (stockDraft.value.trim()) addDraftStocks()
  marketKeys.value = normalizeMarketKeys(marketDraft.value)
  localStorage.setItem(MARKET_PREF_KEY, JSON.stringify(marketKeys.value))
  editingMarkets.value = false
}
function resetMarketEdit() { marketDraft.value = defaultMarketKeys() }
let marketPending
async function refreshMarkets() {
  if (!stockSymbols.value.length) { marketQuotes.value = []; marketFailed.value = false; marketLoaded.value = true; return }
  marketPending?.abort()
  const pending = new AbortController()
  marketPending = pending
  try {
    const query = new URLSearchParams({ symbols: stockSymbols.value.join(',') })
    const result = await requestJson('/api/stocks/tape?' + query, { signal: pending.signal })
    if (!pending.signal.aborted) { marketQuotes.value = result.items ?? []; marketFailed.value = false; marketLoaded.value = true }
  } catch {
    if (!pending.signal.aborted) marketFailed.value = true
  } finally { if (marketPending === pending) marketPending = undefined }
}
const countdown = computed(() => marketClock(marketDays, now.value))
// The countdown knows the minute of the open and the close, and closures that only Schwab reports.
const regularOpen = computed(() => countdown.value?.open ?? props.market?.session === 'RTH')
const sessionName = computed(() => {
  const key = props.market?.session
  if (regularOpen.value) return 'Regular market open'
  if (key === 'RTH') return 'Regular market closed'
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
const feedSymbol = computed(() => typeof status.value?.symbol === 'string' ? status.value.symbol : DEFAULT_SYMBOL)
const feedChartHref = computed(() => chartHref({ symbol: feedSymbol.value }))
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
      await refreshMarkets()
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
  refreshMultiAsset()
  if (!usingSharedStatus.value) {
    check()
    polling = setInterval(() => { if (!document.hidden) check() }, 15000)
  }
})
watch(() => props.profile?.id, refreshMultiAsset)
watch(() => stockSymbols.value.join(','), refreshMarkets)
onBeforeUnmount(() => { clearInterval(clock); clearInterval(polling); pending?.abort(); marketPending?.abort() })
</script>

<template>
  <div class="overview numeric">
    <div class="heading">
      <div><p class="eyebrow">{{ technical ? 'SYSTEM STATUS' : 'PAPER TRADING' }}</p>
        <h1>{{ technical ? 'Technical' : 'Dashboard' }}</h1></div>
      <div class="clock"><strong><i :class="{ open: regularOpen }"></i>{{ sessionName }}</strong>
        <span v-if="countdown" data-testid="market-countdown">{{ countdown.text }}</span>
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
            <div><dt><a :href="feedChartHref">{{ feedSymbol }} chart</a></dt><dd>{{ total.toLocaleString() }} saved Webull minutes
              <small v-if="market?.observed_at">Latest price as of {{ time(market.observed_at) }}</small></dd></div>
          </dl>
          <p>These are the backend’s latest polling results. Saved candles remain available during an outage. Use Refresh Webull on the chart to request new data.</p>
        </section>
        <section class="panel">
          <div class="line"><h2>Webull PaperTrade</h2>
            <button :disabled="checkingPaper" @click="checkPaper">{{ checkingPaper ? 'Checking…' : 'Check PaperTrade' }}</button>
          </div>
          <p>Read-only sandbox check. Prices may be delayed or synthetic. <a :href="paperChartHref">Open PaperTrade chart</a></p>
          <p v-if="paperError" role="alert">{{ paperError }}</p>
          <dl v-if="paperResult" role="status">
            <div><dt>Sandbox accounts</dt><dd>{{ paperStatus(paperResult.accounts) }}</dd></div>
            <div><dt>{{ paperResult.bars?.symbol || feedSymbol }} minute bars</dt><dd>{{ paperStatus(paperResult.bars) }}
              <small v-if="paperResult.bars.latest">Latest sample {{ time(paperResult.bars.latest) }}</small></dd></div>
            <div><dt>Checked</dt><dd>{{ time(paperResult.checked_at) }}</dd></div>
          </dl>
        </section>
        <SchwabStatus mode="panel" />
        <section class="panel" data-testid="technical-multi-asset-feeds">
          <div class="line"><h2>Multi-Asset Feeds</h2><button type="button" @click="refreshMultiAsset">Refresh feeds</button></div>
          <p v-if="!maFeeds.length">No multi-asset feed checks recorded since backend startup yet. Open any market workspace to initialize its feed.</p>
          <dl v-else>
            <div v-for="f in maFeeds" :key="f.venue || f.provider">
              <dt>{{ f.venue || f.provider }} <small>({{ f.mode }})</small></dt>
              <dd>{{ f.status }}<template v-if="f.detail"> · {{ f.detail }}</template><template v-if="f.last_error"> · {{ f.last_error }}</template></dd>
            </div>
          </dl>
        </section>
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
      <section class="panel investing-cta" :data-recommended="guidedDefault ? 'guided' : 'active'" data-testid="dashboard-investing-cta" aria-labelledby="investing-cta-heading">
        <div>
          <p class="eyebrow">{{ guidedDefault ? 'RECOMMENDED FOR YOUR PREFERENCES' : 'PAPER INVESTING' }}</p>
          <h2 id="investing-cta-heading">{{ guidedDefault ? `Guided Investing · ${investingRecommendation.tierLabel}` : 'Automated & Guided Investing' }}</h2>
          <p v-if="guidedDefault">
            {{ investingRecommendation.reason }} Opt in per local paper portfolio; regular automated trading is disabled on opted-in portfolios.
          </p>
          <p v-else>
            Run rule-based Active (24h+) or Legacy strategies in Paper Trade automation, or opt a local paper portfolio into passive Guided Investing.
          </p>
        </div>
        <div class="cta-actions">
          <a v-if="guidedDefault" class="primary" :href="guidedHref" data-testid="dashboard-primary-cta">Open Guided Investing ({{ investingRecommendation.tierLabel }}) →</a>
          <a v-else class="primary" :href="automationHref" data-testid="dashboard-primary-cta">Open Paper Trade automation →</a>
          <a :href="guidedDefault ? automationHref : guidedHref" data-testid="dashboard-secondary-cta">{{ guidedDefault ? 'Paper Trade automation' : 'Guided Investing' }}</a>
          <a :href="labHref" data-testid="dashboard-lab-cta">Automation Lab</a>
        </div>
      </section>
      <section v-if="maOverview" class="panel all-markets" data-testid="dashboard-all-markets" aria-labelledby="all-markets-heading">
        <div class="line">
          <div>
            <h2 id="all-markets-heading">All Markets (Multi-Asset Paper)</h2>
            <small>Dedicated paper accounts across Crypto, Events, Futures, Forex, and Fixed Income &amp; Commodities.</small>
          </div>
          <strong v-if="maOverview.total_accounts > 0">{{ money(Number(maOverview.total_equity)) }} · <span :class="tone(Number(maOverview.total_pnl))">{{ signed(Number(maOverview.total_pnl)) }}</span></strong>
        </div>
        <div class="ma-cards">
          <a v-for="cls in maOverview.asset_classes" :key="cls.asset_class" class="ma-card" :href="multiAssetRoute(cls.asset_class)">
            <div class="ma-card-top">
              <strong>{{ cls.icon }} {{ cls.short_label }}</strong>
              <span v-if="cls.active_automations > 0" class="ma-auto-pill">▶ {{ cls.active_automations }} Auto</span>
              <span v-else-if="cls.paused_automations > 0" class="ma-paused-pill">❚❚ Paused</span>
            </div>
            <div class="ma-card-val">{{ cls.accounts > 0 ? money(Number(cls.equity)) : 'Set up paper account →' }}</div>
            <small v-if="cls.accounts > 0">
              <span :class="tone(Number(cls.total_pnl))">{{ signed(Number(cls.total_pnl)) }} ({{ cls.total_pnl_pct >= 0 ? '+' : '' }}{{ cls.total_pnl_pct }}%)</span>
              · {{ cls.open_positions }} open
            </small>
            <small v-else>Paper-only · built-in 60s guide &amp; automation</small>
          </a>
        </div>
      </section>
      <DashboardAutomation :profile="profile" />
      <section aria-labelledby="markets-heading" class="panel markets">
        <div class="line"><h2 id="markets-heading">Markets</h2><div class="market-actions"><button type="button" @click="beginMarketEdit">Edit</button><a :href="technicalHref">Service details</a></div></div>
        <div v-if="editingMarkets" class="market-editor">
          <div class="line"><div><h3>Customize dashboard cards</h3><small>Show up to {{ DASHBOARD_MARKET_LIMIT }} stock quotes or paper portfolio values on this device.</small></div><button type="button" aria-label="Close market editor" @click="editingMarkets=false">×</button></div>
          <div class="market-add"><label>Add stocks<TickerTextarea v-model="stockDraft" :rows="1" placeholder="Apple, SPY or MSFT" :disabled="draftFull" /></label><button type="button" :disabled="!stockDraft.trim() || draftFull" @click="addDraftStocks">Add</button></div>
          <div v-if="portfolios?.length" class="portfolio-choices"><span>Portfolio values <AutomationBadge :counts="automationCounts(portfolios)" /></span><label v-for="book in portfolios" :key="book.id"><input type="checkbox" :checked="marketDraft.includes(portfolioMarketKey(book.id))" :disabled="draftFull && !marketDraft.includes(portfolioMarketKey(book.id))" @change="toggleDraftPortfolio(book.id)">{{ book.symbol }} {{ book.name }} <AutomationBadge :automation="book.automation" dot-only /></label></div>
          <div class="selected-market-cards"><span v-for="key in marketDraft" :key="key">{{ parseMarketKey(key)?.type === 'stock' ? parseMarketKey(key).id : bookMap[parseMarketKey(key)?.id]?.name || 'Portfolio' }}<button type="button" :aria-label="'Remove ' + key" @click="marketDraft=marketDraft.filter(item=>item!==key)">×</button></span></div>
          <div class="editor-actions"><button type="button" @click="resetMarketEdit">Reset defaults</button><button type="button" @click="editingMarkets=false">Cancel</button><button type="button" class="primary-action" @click="saveMarketEdit">Save cards</button></div>
        </div>
        <p v-if="marketFailed" role="alert">Quotes could not refresh. Showing the latest available values. <button @click="refreshMarkets">Retry</button></p>
        <p v-if="!marketCards.length">No market cards selected. Choose Edit to add stocks or portfolio values.</p>
        <div class="market-grid">
          <article v-for="item in marketCards" :key="item.key">
            <h3><StockIcon v-if="item.type==='stock'" :symbol="item.symbol"/><img v-else-if="item.webull" class="webull-logo" src="/webull.png" alt="Webull"><span v-else class="portfolio-glyph">{{ item.symbol }}</span><a :href="item.href" @click="item.type==='portfolio' && $emit('select', item.id)">{{ item.name }}</a><AutomationBadge :automation="item.automation" /><small v-if="item.type==='stock'">{{ item.symbol }}</small></h3>
            <div class="reading">
              <strong>{{ item.value == null ? (item.missing ? 'Quote unavailable' : 'Waiting for quote…') : money(item.value) }}</strong>
              <span v-if="item.percent != null" :class="tone(item.percent)">Daily {{ dayChange(item.percent) }}</span>
            </div>
            <small v-if="item.amount != null" :class="tone(item.amount)">Daily {{ signed(item.amount) }}</small>
            <small>{{ item.source }}<template v-if="item.delayed"> · delayed</template><template v-if="item.observed_at"> · {{ time(item.observed_at) }}</template></small>
          </article>
        </div>
        <small>Stock cards use the existing Schwab quote service with Webull fallback. Portfolio cards use the latest paper-account valuation. Your selection is saved only in this browser.</small>
      </section>
      <WatchlistMovers v-if="profile" :key="profile.id" :profile="profile" />
      <ComparePanel v-if="profile && portfolios?.length" :profile="profile" :portfolios="portfolios" />
      <NewsPanel :symbol="symbol || ranked[0]?.symbol || ''" :choices="[symbol, ...ranked.map(h => h.symbol)].filter(Boolean)" />
      <section class="panel holdings" aria-labelledby="holdings-heading">
        <div class="line"><h2 id="holdings-heading">Holdings across all paper portfolios <AutomationBadge :counts="automationCounts(portfolios)" /></h2>
          <a :href="liveHref">Open chart →</a></div>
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
      <div class="line"><h2>Paper portfolios <AutomationBadge :counts="automationCounts(portfolios)" /></h2><a class="primary-link" :href="paperHref">Manage paper portfolios</a></div>
      <p v-if="!profile">Waiting for workspace…</p>
      <template v-else>
        <div class="books">
          <a v-for="book in portfolios" :key="book.id" class="panel book" :class="{ current: book.id === currentPortfolioId }" :href="paperHref"
             :aria-current="book.id === currentPortfolioId ? 'true' : undefined" @click="$emit('select', book.id)">
            <span class="book-kind" :data-kind="accountKind(book).id">{{ accountKind(book).short }}<template v-if="book.id === currentPortfolioId"> · CURRENT</template></span>
            <span v-if="book.guided_plan?.status === 'active'" class="book-guided" data-testid="guided-plan-badge">GUIDED · {{ book.guided_plan.tier.toUpperCase() }}</span>
            <h2><img v-if="book.webull" class="webull-logo" src="/webull.png" alt="Webull"><template v-else>{{ book.symbol }}</template> {{ book.name }} <AutomationBadge :automation="book.automation" /> <span>↗</span></h2>
            <div class="price">{{ money(book.value) }}</div>
            <strong v-if="book.day_change != null" :class="tone(book.day_change)">Daily {{ signed(book.day_change) }}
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
.clock span { display:block; margin-top:4px; font-size:14px; font-variant-numeric:tabular-nums; }
i { display:inline-block; width:9px; height:9px; background:#829188; border-radius:50%; margin-right:8px; }
i.open { background:#108354; }
.panel { padding:24px; margin-bottom:22px; }
h2 { font-size:19px; overflow-wrap:anywhere; }
h2 span { color:#62756b; font-weight:400; margin-left:8px; }
.markets { border-top:4px solid #285940; }
.market-actions, .editor-actions { display:flex; align-items:center; flex-wrap:wrap; gap:12px; }
.market-editor { margin:18px 0; padding:16px; border:1px solid #cad9cf; border-radius:10px; background:#f6faf7; }
.market-editor h3 { margin:0; }
.market-add { display:grid; grid-template-columns:minmax(0,1fr) auto; align-items:end; gap:10px; margin:16px 0; }
.market-add label { display:grid; gap:6px; }
.portfolio-choices { display:flex; flex-wrap:wrap; gap:8px 16px; margin:12px 0; }
.portfolio-choices > span { width:100%; font-weight:600; }
.selected-market-cards { display:flex; flex-wrap:wrap; gap:8px; margin:14px 0; }
.selected-market-cards > span { display:inline-flex; align-items:center; gap:6px; padding:6px 8px; border:1px solid #cad9cf; border-radius:7px; background:white; }
.selected-market-cards button { border:0; padding:0 3px; background:transparent; }
.editor-actions { justify-content:flex-end; }
.market-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:20px; margin:20px 0; }
.market-grid article, .holding { border-top:1px solid #dbe5dd; padding-top:14px; }
.market-grid h3 { display:grid; grid-template-columns:auto 1fr; align-items:center; gap:0 8px; margin:0; font-size:16px; }
.market-grid h3 small { grid-column:2; margin:0; font-size:11px; }
.market-grid h3 a { color:inherit; text-decoration:none; }
.market-grid h3 a:hover { text-decoration:underline; }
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
.investing-cta { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:16px; border-left:4px solid #285940; }
.investing-cta h2 { margin:4px 0 6px; }
.investing-cta p { margin:0; max-width:64ch; }
.cta-actions { display:flex; flex-wrap:wrap; align-items:center; gap:14px; }
.book-guided { display:inline-block; margin-left:6px; margin-bottom:6px; padding:1px 6px; border:1px solid #286b55; border-radius:2px; font:700 10px/1.5 var(--term-mono); letter-spacing:.06em; color:#245640; background:#e9f3eb; }
[data-theme=dark] #app .book-guided { color:#86efac; border-color:#2e6f52; background:#0d2118; }
.books { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr)); gap:16px; }
.book { text-decoration:none; color:inherit; margin:0; }
.book.current { border-color:var(--term-accent); box-shadow:inset 0 3px 0 var(--term-accent); }
.book-kind { display:inline-block; margin-bottom:6px; padding:1px 6px; border:1px solid currentColor; border-radius:2px; font:700 10px/1.5 var(--term-mono); letter-spacing:.06em; color:var(--term-text-muted); }
.book-kind[data-kind="webull_paper"] { color:#0b5cad; }
.book.current .book-kind { color:var(--term-accent); }
[data-theme=dark] #app .book.current { border-color:var(--term-accent); }
[data-theme=dark] #app .book-kind { color:var(--term-text-muted); }
[data-theme=dark] #app .book-kind[data-kind="webull_paper"] { color:#60a5fa; }
[data-theme=dark] #app .book.current .book-kind { color:var(--term-accent-hover); }
.book:hover { border-color:#64907b; }
.book .line, dl div { border-top:1px solid #e4ebe5; padding-top:14px; margin-top:18px; }
.gain { color:#087247; }
.loss { color:#ab3434; }
.all-markets { border-top:4px solid #1d4ed8; }
.ma-cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:10px; margin-top:14px; }
.ma-card { display:grid; gap:4px; padding:12px; border:1px solid #dbe5dd; border-radius:8px; color:inherit; text-decoration:none; }
.ma-card:hover { border-color:#285940; }
.ma-card-top { display:flex; justify-content:space-between; align-items:center; gap:6px; font-size:13.5px; }
.ma-card-val { font-size:18px; font-weight:600; }
.ma-auto-pill { padding:1px 6px; border-radius:99px; background:#dcfce7; color:#166534; font-size:10.5px; font-weight:700; }
.ma-paused-pill { padding:1px 6px; border-radius:99px; background:#fef3c7; color:#92400e; font-size:10.5px; font-weight:700; }
[data-theme=dark] .ma-card { border-color:#29362e; }
dd { margin:0; text-align:right; }
dt { text-transform:none; }
@media(max-width:680px) { .clock, dd { text-align:left; } .panel { padding:18px; } .actions { width:100%; } dl div { align-items:flex-start; flex-direction:column; } }
[data-theme=dark] .market-editor { background:#080b09; border-color:#29362e; }
[data-theme=dark] .selected-market-cards > span { background:#000; border-color:#29362e; }
</style>
