<script setup>
import { nextTick, computed, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import Watchlists from './components/Watchlists.vue'
import AutomationDesk from './components/AutomationDesk.vue'
import GuidedInvesting from './components/GuidedInvesting.vue'
import PerformancePage from './components/PerformancePage.vue'
import WatchlistScanner from './components/WatchlistScanner.vue'
import FillAlerts from './components/FillAlerts.vue'
import StockSearch from './components/StockSearch.vue'
import ChartPositions from './components/ChartPositions.vue'
import { sessionIcons } from './quoteView'
import StockSummary from './components/StockSummary.vue'
import TradingChart from './components/TradingChart.vue'
import ChartEngineSwitch from './components/ChartEngineSwitch.vue'
import ComparePanel from './components/ComparePanel.vue'
import ChartTimeControls from './components/ChartTimeControls.vue'
import ChartDecision from './components/ChartDecision.vue'
import ChartAgentChat from './components/ChartAgentChat.vue'
import { explainInChatKey } from './explain'
import { liveStatus, readLiveStatus, resetLiveStatus } from './liveStatus'
import { KILL_MODE_NAMES, killMode } from './liveAccounts'
import EnvironmentSwitch from './components/EnvironmentSwitch.vue'
import LiveAccounts from './components/LiveAccounts.vue'
import LiveAutomation from './components/LiveAutomation.vue'
import LiveBar from './components/LiveBar.vue'
import MarketNotice from './components/MarketNotice.vue'
import WatchButton from './components/WatchButton.vue'
import LiveChartTrade from './components/LiveChartTrade.vue'
import LiveExpiryAlerts from './components/LiveExpiryAlerts.vue'
import LiveGate from './components/LiveGate.vue'
import DecisionVoice from './components/DecisionVoice.vue'
import ListPopout from './components/ListPopout.vue'
import PaperAccount from './components/PaperAccount.vue'
import { announceChart, answerPopout } from './chartLink'
import PaperAutomation from './components/PaperAutomation.vue'
import PaperPortfolios from './components/PaperPortfolios.vue'
import ProfileSettings from './components/ProfileSettings.vue'
import ReplayControls from './components/ReplayControls.vue'
import Overview from './components/Overview.vue'
import Backtest from './components/Backtest.vue'
import Analyzer from './components/Analyzer.vue'
import EngineStatus from './components/EngineStatus.vue'
import AutomationLab from './components/AutomationLab.vue'
import MarketsMenu from './components/markets/MarketsMenu.vue'
import CryptoWorkspace from './components/markets/CryptoWorkspace.vue'
import EventsWorkspace from './components/markets/EventsWorkspace.vue'
import FuturesWorkspace from './components/markets/FuturesWorkspace.vue'
import ForexWorkspace from './components/markets/ForexWorkspace.vue'
import FixedIncomeWorkspace from './components/markets/FixedIncomeWorkspace.vue'
import WelcomeBack from './components/WelcomeBack.vue'
import NavDrawer from './components/NavDrawer.vue'
import TickerTape from './components/TickerTape.vue'
import AuthScreen from './components/AuthScreen.vue'
import OnboardingWizard from './components/OnboardingWizard.vue'
import PortfolioSwitcher from './components/PortfolioSwitcher.vue'
import {
  AUTH_CHANGED_KEY, PROFILE_KEY, analyzerHorizon, automationHorizon, broadcastAuthChange, dashboardSymbols,
  fetchCurrentAccount, loadPreferences, onboardingSkippedKey, portfolioAutomation, portfolioKey, recommendedGuidedTier,
  resolveActiveProfile, signOut,
} from './accounts.js'
import {
  IS_LIVE, LIVE, MAIN_ENVIRONMENT_KEY, PAGE_ENVIRONMENT, PAPER, announceEnvironment, chatAllowed, endEnvironment, liveAccess, mainEnvironment,
  paperRunning,
} from './environment.js'
import { marketClock, marketDays } from './marketDays'
import { savedReplay } from './replaySession'
import { focusTickerSearch } from './tickerKey'
import { askBlockedReason } from './assessmentView'
import { postJson, requestJson } from './api'
import { candleIndex, indicatorColor, mergeCandleDelta, utcDate, utcTime } from './chartData'
import {
  ACCOUNT_VIEWS,
  CHART_POPOUTS,
  LIVE_NAV_ITEMS,
  MARKET_NAV_ITEMS,
  MULTI_ASSET_VIEWS,
  PRIMARY_NAV_ITEMS,
  SETTINGS_NAV_ITEMS,
  STOCK_SYMBOL_PATTERN,
  TRADING_SESSIONS,
  chartHref,
  isHashOnlyNavigation,
  liveSocketUrl,
  LIST_POPOUTS,
  openPopoutWindow,
  parseRoute,
  popoutHref,
  popoutSnapshotKey,
  readPopoutSnapshot,
  routeHref,
  switchHref,
  viewEnvironment,
  withSymbolHref,
} from './routes'
import {
  DEFAULT_POLL_MS,
  TECHNICAL_POLL_MS,
  createEngineTelemetryPoller,
  initialEngineTelemetryState,
} from './engineTelemetry'
import './style.css'

const props = defineProps({ initialAuthMode: { type: String, default: '' } })
const emit = defineEmits(['open-demo'])
if (IS_LIVE && parseRoute(location.href).env !== LIVE) {
  // A pop-out that lost the value from its URL stays LIVE by its window name; put it back so every link agrees.
  const url = new URL(location.href)
  url.searchParams.set('env', LIVE)
  history.replaceState(history.state, '', url)
}
const route = ref(parseRoute(location.href))
const navItems = IS_LIVE ? LIVE_NAV_ITEMS : PRIMARY_NAV_ITEMS
const marketItems = IS_LIVE ? [] : MARKET_NAV_ITEMS
const settingsItems = IS_LIVE ? [] : SETTINGS_NAV_ITEMS
const drawerOpen = ref(false)
const menuButton = ref(null)
function closeDrawer() {
  drawerOpen.value = false
  menuButton.value?.focus({ preventScroll: true })
}
const tapeOn = ref(localStorage.getItem('bullward-ticker-tape') !== 'off')
watch(tapeOn, value => localStorage.setItem('bullward-ticker-tape', value ? 'on' : 'off'))
const dashboardHref = routeHref('dashboard')
const paperHref = IS_LIVE ? '' : routeHref('paper')
const profileHref = routeHref('profile')
const popout = computed(() => route.value.popout)
// Order ticket and automation sections load their own data; chart pop-outs reuse the opener's snapshot.
const listPopout = computed(() => LIST_POPOUTS.includes(popout.value))
const panelPopout = computed(() => Boolean(popout.value) && !CHART_POPOUTS.includes(popout.value))
const view = computed(() => route.value.view)
// PAPER and LIVE (Prompt 87). A page keeps its environment while it is open; the switch loads the other one.
const otherEnvironment = computed(() => [null, PAGE_ENVIRONMENT].includes(viewEnvironment(view.value)) ? '' : viewEnvironment(view.value))
const pageLabel = computed(() => ({ dashboard: 'Dashboard', paper: 'Paper portfolios', accounts: 'Accounts', 'live-automation': 'Live Automation' })[view.value] ??
  [...PRIMARY_NAV_ITEMS, ...MARKET_NAV_ITEMS, ...SETTINGS_NAV_ITEMS].find(item => item.view === view.value)?.label ?? 'This page')
let environmentEnded = false
function switchEnvironment(target) {
  if (switchBlocked.value) return
  environmentEnded = true
  endEnvironment()
  workspaceRead?.abort()
  location.assign(switchHref(location.href, target))
}
// The browser can bring the old page back from memory with its requests cancelled: load it again.
function onPageShow(event) { if (event.persisted && environmentEnded) location.reload() }
const mainWindow = ref(null)
const environmentMismatch = computed(() => Boolean(popout.value && mainWindow.value && mainWindow.value !== PAGE_ENVIRONMENT))
function readMainWindow() { if (popout.value) mainWindow.value = mainEnvironment(window) }
const liveGated = computed(() => IS_LIVE && !otherEnvironment.value && view.value !== 'profile' && !ACCOUNT_VIEWS.includes(view.value) && access.value !== 'ok')
const access = computed(() => liveAccess({ loaded: authLoaded.value, profile: profile.value, account: account.value }))
// The chart feed and the workspace polling of a LIVE page run only while it is open, never behind the gate.
const liveOpen = computed(() => IS_LIVE && !otherEnvironment.value && access.value === 'ok')
const chatReady = computed(() => chatAllowed({ profile: profile.value, screen: accountScreen.value, elsewhere: otherEnvironment.value, live: IS_LIVE, access: access.value }))
// A session that was read before the backend stopped answering is not the current one.
const liveSession = computed(() => workspaceError.value ? undefined : marketPhase.value)
const paperAutomationRuns = computed(() => IS_LIVE && !popout.value && access.value === 'ok' &&
  workspace.value?.portfolio_profile_id === profileId.value && paperRunning(workspace.value))
const paperAutomationHref = routeHref('automation', { env: PAPER })
const invalidRoute = computed(() => route.value.invalid ? route.value.invalidReason : '')
const symbolNotice = ref(route.value.symbolNotice || '')
const popoutReturnHref = computed(() =>
  replay.value
    ? routeHref('replay')
    : chartHref({ symbol: symbol.value, paperFeed: sandbox.value, session: session.value }),
)
function openPanel(panel) {
  const href = popoutHref(location.href, {
    replay: replay.value,
    panel,
    session: session.value,
    symbol: symbol.value,
    sandbox: sandbox.value,
  })
  if (!href) return
  const settings = { enabledIndicators: enabledIndicators.value, selected: selectedTime.value, interval: interval.value, range: range.value }
  try {
    sessionStorage.setItem(popoutSnapshotKey(PAGE_ENVIRONMENT), JSON.stringify({ ...settings, rows: rows.value, context: replayContext.value, indicators: indicators.value }))
  } catch {
    // Long histories can exceed the storage quota. Live pop-outs reload their own candles, so keep the view settings.
    try { sessionStorage.setItem(popoutSnapshotKey(PAGE_ENVIRONMENT), JSON.stringify(settings)) } catch { /* storage unavailable */ }
  }
  openPopoutWindow(href, panel)
}
function openOrderPopout() {
  openPopoutWindow(popoutHref(location.href, { panel: 'order', symbol: orderSymbol.value, session: session.value }), 'order', { width: 1000, height: 860 })
}
function openListPopout({ panel, list }) {
  openPopoutWindow(popoutHref(location.href, { panel, list, symbol: symbol.value, session: session.value }), panel, { width: 400, height: 780 })
}
// A list pop-out may ask this window's PAPER chart for another ticker, and marks the ticker the chart shows.
function onWindowMessage(event) {
  if (!IS_LIVE && liveView.value && !popout.value && !sandbox.value) answerPopout(event, selectSymbol, () => symbol.value)
}
const rows = ref([])
const crossoversExpanded = ref(false)
const candlesExpanded = ref(false)
const candlePage = ref(0)
const CANDLE_PAGE_SIZE = 100
const CHART_PAGE_SIZE = 1500
const chartStart = ref(null)
const showSmaMarkers = ref(false)
const indicatorTypes = { sma: 'SMA', ema: 'EMA', rsi: 'RSI', macd: 'MACD', vwap: 'VWAP' }
const enabledIndicators = ref({ sma: true, ema: false, rsi: false, macd: false, vwap: false })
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
const paperPanel = ref(null)
const automationBusy = ref(false)
const smaWindows = ref({ short: 2, long: 3 })
const restored = savedReplay()
const desk = computed(() => view.value === 'automation')
const guidedPage = computed(() => view.value === 'guided')
const performancePage = computed(() => view.value === 'performance')
const listsPage = computed(() => view.value === 'watchlists')
const replay = computed(() => view.value === 'replay')
const backtest = computed(() => view.value === 'backtest')
const labView = computed(() => view.value === 'lab')
const cryptoView = computed(() => view.value === 'crypto')
const eventsView = computed(() => view.value === 'events')
const futuresView = computed(() => view.value === 'futures')
const forexView = computed(() => view.value === 'forex')
const fixedIncomeView = computed(() => view.value === 'fixed-income')
const multiAssetView = computed(() => MULTI_ASSET_VIEWS.includes(view.value))
const analyzerView = computed(() => view.value === 'analyzer')
const technical = computed(() => view.value === 'technical')
const dashboard = computed(() => view.value === 'dashboard')
const paper = computed(() => view.value === 'paper')
const profilePage = computed(() => view.value === 'profile')
const voice = computed(() => view.value === 'voice')
const liveView = computed(() => view.value === 'live')
const tapeShown = computed(() => tapeOn.value && !popout.value && !profilePage.value && !replay.value && !backtest.value && !labView.value && !multiAssetView.value && !voice.value && !accountScreen.value)
const stockSymbolPattern = STOCK_SYMBOL_PATTERN
const symbol = ref(route.value.symbol)
const cadence=ref(Number(localStorage.getItem('chart-refresh'))||5)
function changeCadence(){
  localStorage.setItem('chart-refresh',String(cadence.value))
  connect()
}
const side = ref('')
const orderSymbol = ref(symbol.value)
const draft = ref(symbol.value)
function chooseOrderStock() {
  if (portfolioLocked.value || !stockSymbolPattern.test(targetTicker.value)) return false
  orderSymbol.value = draft.value = targetTicker.value
  return true
}
async function showOrderChart() {
  if (!chooseOrderStock()) return
  selectSymbol(orderSymbol.value)
  await nextTick()
  document.querySelector('.market-session')?.scrollIntoView()
}
watch(symbol, value => { orderSymbol.value = draft.value = value; side.value = '' })
const targetTicker = computed(() => draft.value.trim().toUpperCase())
let opener
async function openSide(name) {
  if (!side.value) opener = document.activeElement
  side.value = name
  await nextTick()
  const target = document.getElementById(name === 'chat' ? 'chart-agent-question' : 'decision-title')
  target?.closest('.side-open')?.scrollTo(0, 0)
  if (name === 'analysis') document.querySelector('.chart-panel')?.scrollIntoView({ block: 'start' })
  target?.focus({ preventScroll: true })
}
function closeSide() {
  side.value = ''
  opener?.focus({ preventScroll: true })
}

const sessions = TRADING_SESSIONS
const sandbox = computed(() => route.value.sandbox)
const session = ref(route.value.session)
const barsStatus = ref({})
const refreshing = ref(false)
const workspace = ref(null)
const workspaceError = ref('')
const workspaceCheckedAtMs = ref(null)
const workspacePolled = computed(() => !IS_LIVE && !replay.value && !profilePage.value && !voice.value && !backtest.value && !labView.value && !multiAssetView.value && !analyzerView.value && !ACCOUNT_VIEWS.includes(view.value) && (!popout.value || panelPopout.value))
const marketsOverview = ref(null)
let marketsOverviewTicket = 0
async function refreshMarketsOverview(id = profileId.value) {
  if (IS_LIVE || !id) { marketsOverview.value = null; return }
  const ticket = ++marketsOverviewTicket
  try {
    const data = await requestJson('/api/markets/overview?profile_id=' + encodeURIComponent(id))
    if (ticket === marketsOverviewTicket && id === profileId.value) marketsOverview.value = data
  } catch { /* Keep last known summary; multi-asset workspaces load directly. */ }
}
const engineTelemetry = ref(initialEngineTelemetryState())
let telemetryPoller
function refreshEngineTelemetry() {
  telemetryPoller?.refresh({ manual: true })
}
function onTelemetryVisibility() {
  telemetryPoller?.handleVisibilityChange()
}
function onTelemetryOnline() {
  telemetryPoller?.handleOnline()
}
const storedProfileAtStart = Boolean(localStorage.getItem(PROFILE_KEY))
const profileId = ref(localStorage.getItem(PROFILE_KEY))
const portfolioId = ref(null)
const profile = computed(() => workspace.value?.profiles.find(item => item.id === profileId.value))
// Local accounts: the session is an HttpOnly cookie; the page only learns which account it belongs to.
const account = ref(null)
// A LIVE danger is never hidden behind a PAPER page: there the status of the signed-in profile is read as well. It only reads.
const LIVE_WATCH_MS = 30_000
const liveWatched = computed(() => !IS_LIVE && !popout.value && profile.value?.has_credentials && account.value?.id === profile.value.id ? profile.value.id : null)
const liveDanger = computed(() => {
  if (!liveWatched.value) return ''
  const alerts = liveStatus.view?.automation?.alerts ?? [], mode = killMode(liveStatus.view), [first] = alerts
  if (!first && !mode) return ''
  return [mode && `Kill switch on: ${KILL_MODE_NAMES[mode]}`, first && `${alerts.length} automation ${alerts.length === 1 ? 'alert' : 'alerts'}: ${first.account ? first.name + ': ' : ''}${first.text}`,
    liveStatus.error && 'last known'].filter(Boolean).join(' · ')
})
const liveDangerLinks = [['LIVE Automation', routeHref('live-automation', { env: LIVE })], ['LIVE Accounts', routeHref('accounts', { env: LIVE })]]
let liveWatch
watch(liveWatched, id => {
  if (IS_LIVE) return          // the LIVE bar reads there
  clearInterval(liveWatch)
  resetLiveStatus(id)
  if (!id) return
  readLiveStatus()
  liveWatch = setInterval(() => { if (!document.hidden) readLiveStatus() }, LIVE_WATCH_MS)
})
onBeforeUnmount(() => clearInterval(liveWatch))
const authLoaded = ref(false)
const accountReads = new AbortController()
const preferences = ref(null)
const authMode = ref(props.initialAuthMode || (view.value === 'signup' ? 'signup' : 'signin'))
const claimRequested = new URLSearchParams(location.search).get('claim') === '1'
const needsSignIn = computed(() => authLoaded.value && Boolean(profile.value?.has_credentials) && account.value?.id !== profile.value?.id)
const localProfiles = computed(() => (workspace.value?.profiles ?? []).filter(item => !item.has_credentials && item.id !== profile.value?.id))
const accountScreen = computed(() => {
  if (view.value === 'onboarding') return needsSignIn.value ? 'signin' : profile.value ? 'onboarding' : ''
  if (view.value === 'signin' || view.value === 'signup') {
    if (claimRequested && authMode.value === 'signup' && profile.value && !profile.value.has_credentials) return 'claim'
    return authMode.value
  }
  // LIVE explains why it needs a sign-in before it asks for one (LiveGate).
  if (IS_LIVE && view.value !== 'profile') return ''
  return needsSignIn.value ? authMode.value : ''
})
const authTarget = computed(() => accountScreen.value === 'claim' || (needsSignIn.value && accountScreen.value === 'signin') ? profile.value : null)
const activePreferences = computed(() => preferences.value?.profile_id === profileId.value ? preferences.value : null)
async function refreshAccount() {
  try {
    const current = await fetchCurrentAccount(accountReads.signal)
    if (!accountReads.signal.aborted) account.value = current.account
  } catch { /* Keep the last known state; protected writes still fail safely on the server. */ }
  if (!accountReads.signal.aborted) authLoaded.value = true
}
let preferencesRead = 0
async function refreshPreferences(id = profileId.value) {
  if (!id) return
  const ticket = ++preferencesRead
  try {
    const next = await loadPreferences(id, accountReads.signal)
    if (!accountReads.signal.aborted && ticket === preferencesRead) preferences.value = { ...next, profile_id: id }
  } catch { if (ticket === preferencesRead) preferences.value = null }
}
watch(profileId, id => { preferences.value = null; refreshPreferences(id); refreshMarketsOverview(id) })
function goTo(href) { location.assign(href) }
async function authenticated(result) {
  account.value = result.account
  preferences.value = result.preferences ? { ...result.preferences, profile_id: result.account.id } : null
  await refreshWorkspace({ profile: result.account.id })
  if (result.created && !result.preferences?.completed) goTo(routeHref('onboarding'))
  else if (ACCOUNT_VIEWS.includes(view.value)) goTo(dashboardHref)
}
function changeAuthMode(mode) {
  authMode.value = mode
  if (view.value === 'signin' || view.value === 'signup') history.replaceState(history.state, '', routeHref(mode))
}
function useProfile(id) {
  selectProfile(id)
  if (ACCOUNT_VIEWS.includes(view.value)) goTo(dashboardHref)
}
function leaveAccountScreen() {
  if (needsSignIn.value && localProfiles.value.length) return useProfile(localProfiles.value[0].id)
  goTo(view.value === 'onboarding' && activePreferences.value?.updated_at ? profileHref : dashboardHref)
}
function onboardingSaved(saved) {
  preferences.value = { ...saved, profile_id: profileId.value }
  goTo(dashboardHref)
}
function skipOnboarding() {
  try { localStorage.setItem(onboardingSkippedKey(profileId.value), '1') } catch { /* storage blocked */ }
  goTo(activePreferences.value?.updated_at ? profileHref : dashboardHref)
}
async function signOutAccount() {
  try { await signOut() } catch { /* The cookie may already be gone; refresh state either way. */ }
  account.value = null
  broadcastAuthChange()
  authMode.value = 'signin'
  await Promise.all([refreshAccount(), refreshWorkspace()])
}
let storedSelectionPending = false
function onStorage(event) {
  if (event.key === MAIN_ENVIRONMENT_KEY) { readMainWindow(); return }
  // AC7-2: a sign-in or sign-out in another tab changes which preferences this tab may read, with the same profile.
  if (event.key === AUTH_CHANGED_KEY) { refreshAccount().then(() => refreshWorkspace()).then(() => refreshPreferences()); return }
  if (!event.newValue || (event.key !== PROFILE_KEY && event.key !== portfolioKey(profileId.value))) return
  // Keep profile and portfolio choices consistent across tabs and pop-outs of this workstation. A busy tab
  // (order, automation or decision in flight) applies the latest stored choice once it unlocks (Prompt 87, G19).
  if (portfolioLocked.value) { storedSelectionPending = true; return }
  applyStoredSelection()
}
function applyStoredSelection() {
  const storedProfile = localStorage.getItem(PROFILE_KEY)
  if (storedProfile && storedProfile !== profileId.value) { selectProfile(storedProfile, { persist: false }); return }
  const storedPortfolio = localStorage.getItem(portfolioKey(profileId.value))
  if (storedPortfolio && storedPortfolio !== portfolioId.value) selectPortfolio(storedPortfolio, { persist: false })
}
// LIVE has no paper portfolio, so nothing on a LIVE page can show one or send its id.
const portfolios = computed(() => IS_LIVE ? [] : workspace.value?.portfolios.filter(item => item.profile_id === profileId.value) ?? [])
const portfolio = computed(() => portfolios.value.find(item => item.id === portfolioId.value))
const chartAutomation = computed(() => {
  const automation = portfolioAutomation(portfolio.value)
  if (automation?.tickers.includes(symbol.value)) {
    return { running: 'On', paused: 'Paused', waiting_open: 'Waiting for the open' }[automation.state]
  }
  if (automationActive.value && !automation) return 'On'
  const symbols = portfolio.value?.automated_symbols
  if (workspaceError.value || !symbols) return 'Unknown'
  return symbols.includes(symbol.value) ? 'On' : 'Off'
})
const orderBusy = ref(false)
const switchBlocked = computed(() => orderBusy.value || liveStatus.held > 0)        // a LIVE request waits for its answer
const portfolioLocked = computed(() => orderBusy.value || (automationActive.value && !desk.value) || automationBusy.value || decisionBusy.value)
// The chart reads the selected paper portfolio for its position, orders, fills and automation levels. Chart trading is
// for local paper portfolios on the live chart only: never LIVE, replay, the Webull PaperTrade chart or Webull-linked books.
const chartPortfolio = computed(() => !IS_LIVE && !replay.value && !sandbox.value && portfolio.value ? portfolio.value : null)
const chartBook = computed(() => chartPortfolio.value && !chartPortfolio.value.webull ? chartPortfolio.value.id : null)
const chartTradable = computed(() => Boolean(chartBook.value && !portfolioLocked.value))
watch(portfolioLocked, locked => {
  if (!locked && storedSelectionPending) { storedSelectionPending = false; applyStoredSelection() }
})
let workspaceRead, workspacePolling
const intervals = { '1m': '1 minute', '5m': '5 minutes', '15m': '15 minutes', '1h': '1 hour', '1d': 'Daily' }
const interval = ref(replay.value && restored?.selection?.interval in intervals ? restored.selection.interval : '1m')
const ranges = {
  '1H': { label: 'Last hour', seconds: 3600, interval: '1m' },
  '1D': { label: 'Last day', seconds: 86400, interval: '5m' },
  '5D': { label: 'Last five days', seconds: 5 * 86400, interval: '15m' },
  '1M': { label: 'Last 30 days', seconds: 30 * 86400, interval: '1h' },
  All: { label: 'All loaded candles', seconds: null },
}
const range = ref(replay.value ? '1H' : '1D')
const dark = ref(localStorage.getItem('bullward-theme') === 'dark')
const playing = ref(false)
watch(dark, value => {
  document.documentElement.dataset.theme = value ? 'dark' : 'light'
  localStorage.setItem('bullward-theme', document.documentElement.dataset.theme)
}, { immediate: true })
const stats = computed(() => {
  const end = rows.value.at(-1)
  if (!end) return null
  const seconds = ranges[range.value].seconds
  const cutoff = Date.parse(end.timestamp) - seconds * 1000
  const bars = seconds ? rows.value.filter(row => Date.parse(row.timestamp) > cutoff) : rows.value
  let low = Infinity, high = -Infinity, volume = 0, known = 0
  for (const row of bars) {
    if (row.low != null) low = Math.min(low, row.low)
    if (row.high != null) high = Math.max(high, row.high)
    if (row.volume != null) { volume += row.volume; known++ }
  }
  return { low, high, volume: known ? volume : null, partial: known < bars.length,
    open: bars[0].open, close: end.close, start: bars[0].timestamp, end: end.timestamp }
})
const intervalLocked = computed(() => (replay.value && Boolean(popout.value)) ||
  replayBusy.value || automationActive.value || automationBusy.value)
const source = ref(sandbox.value ? 'Webull PaperTrade' : 'Webull')
const sourceTime = ref(null)
const now = ref(Date.now())
const feedStatus = ref('connecting')
const socketStatus = ref('Connecting')
const scheduled = ref('unknown')
const latestMinute = ref(null)
const marketPhase = computed(() => scheduled.value !== 'unknown' ? scheduled.value : workspace.value?.market?.session)
const countdown = computed(() => marketClock(marketDays, now.value))
const showViewer = computed(() => !replay.value && !sandbox.value && !popout.value && profile.value && portfolio.value)
const chartSessions = { ...sessions }
for (const [key, icon] of Object.entries(sessionIcons)) chartSessions[key] = icon + ' ' + sessions[key]
const chartStatus = computed(() => {
  const phase = scheduled.value
  const label = chartSessions[phase] || ''
  if (socketStatus.value !== 'Connected') return { state: 'stopped', text: 'Disconnected' }
  if (phase === 'closed') return { state: 'closed', text: 'Market closed' }
  if (!label) return { state: 'closed', text: 'Schedule unavailable' }
  if (session.value !== 'ALL' && session.value !== phase) {
    return { state: 'closed', text: sessions[session.value] + ' closed · ' + label }
  }
  const age = now.value - Date.parse(latestMinute.value)
  const polling = ['updated', 'connecting'].includes(barsStatus.value[phase]) ||
    (phase === 'RTH' && feedStatus.value === 'live')
  if (!polling || !(age >= 0 && age <= 180000)) return { state: 'delayed', text: label + ' · Delayed or stopped' }
  return { state: 'live', text: label + ' · Live' }
})
watch(() => replay.value && playing.value,
  active => document.documentElement.classList.toggle('streaming', active), { immediate: true })
const indicators = ref({ series: [], crossovers: [] })
const closedRows = computed(() => rows.value.filter(row => row.ended))
const indicatorFields = ['timestamp', 'close', 'high', 'low', 'volume', 'observed_minutes', 'expected_minutes']
let indicatorPending
async function calculateChartIndicators() {
  indicatorPending?.abort()
  if (!closedRows.value.length) {
    indicators.value = { series: [], crossovers: [] }
    return
  }
  const request = new AbortController()
  indicatorPending = request
  try {
    const result = await postJson('/api/indicators/calculate', {
      ...smaWindows.value, interval: interval.value, include: ['ema', 'rsi', 'macd', 'vwap'],
      candles: closedRows.value.map(({ timestamp, close, high, low, volume, ended, observed_minutes, expected_minutes }) =>
        ({ timestamp, close, high, low, volume, ended, observed_minutes, expected_minutes })),
    }, request.signal)
    if (!request.signal.aborted) indicators.value = result
  } catch {
    if (!request.signal.aborted) indicators.value = { series: [], crossovers: [] }
  }
}
watch([closedRows, interval], ([nextRows, nextInterval], previous) => {
  if (popout.value && replay.value) return
  const [oldRows, oldInterval] = previous ?? []
  const sameInput = oldRows?.length === nextRows.length && nextInterval === oldInterval && nextRows.every((row, index) =>
    row === oldRows[index] || indicatorFields.every(field => row[field] === oldRows[index][field]))
  if (!sameInput) calculateChartIndicators()
}, { immediate: true })
const chartIndicators = computed(() => ({
  ...indicators.value, series: indicators.value.series.filter(item => enabledIndicators.value[item.type]),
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
const selected = computed(() => {
  const row = rows.value[candleIndex(rows.value, selectedTime.value)]
  return row?.timestamp === selectedTime.value ? row : undefined
})
const chartStartIndex = computed(() => range.value === 'All' || !chartStart.value
  ? 0 : candleIndex(rows.value, chartStart.value))
const chartRows = computed(() => chartStartIndex.value ? rows.value.slice(chartStartIndex.value) : rows.value)
const lastCandlePage = computed(() => Math.max(0, Math.ceil(rows.value.length / CANDLE_PAGE_SIZE) - 1))
const currentCandlePage = computed(() => Math.min(candlePage.value, lastCandlePage.value))
const candlePageEnd = computed(() => rows.value.length - currentCandlePage.value * CANDLE_PAGE_SIZE)
const candlePageRows = computed(() => rows.value.slice(Math.max(0, candlePageEnd.value - CANDLE_PAGE_SIZE), candlePageEnd.value))
const selectedOutsidePage = computed(() => selected.value &&
  (selectedTime.value < candlePageRows.value[0]?.timestamp || selectedTime.value > candlePageRows.value.at(-1)?.timestamp))
const latest = computed(() => rows.value.at(-1))
const historyStatus = computed(() => {
  const statuses = session.value === 'ALL' ? Object.values(barsStatus.value) : [barsStatus.value[session.value]]
  if (!statuses.length || statuses.includes('connecting')) return 'Checking Webull history'
  if (statuses.every(value => value === 'updated')) return 'Webull OpenAPI history connected'
  if (statuses.includes('updated')) return 'Some sessions could not refresh'
  if (statuses.includes('subscription')) return 'OpenAPI denied the stock data subscription'
  return feedLabels[statuses[0]] ?? 'Checking Webull history'
})
const selectedIndicators = computed(() => {
  return chartIndicators.value.series.map(item => {
    const point = item.points[candleIndex(item.points, selectedTime.value)]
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
  if (!nextRows.length || !rows.value.length || nextRows[0].timestamp !== rows.value[0].timestamp) {
    candlePage.value = 0
    chartStart.value = nextRows.at(-CHART_PAGE_SIZE)?.timestamp ?? nextRows[0]?.timestamp ?? null
  }
  rows.value = nextRows
  if (!selected.value) selectionPinned.value = false
  if (followLatest || !selected.value) selectedTime.value = latest.value?.timestamp ?? ''
}

function loadOlder() {
  if (chartStartIndex.value > 0) {
    chartStart.value = rows.value[Math.max(0, chartStartIndex.value - CHART_PAGE_SIZE)].timestamp
  }
}

function selectCandle(timestamp) {
  if (chartStartIndex.value > 0 && timestamp < chartStart.value) {
    const index = candleIndex(rows.value, timestamp)
    chartStart.value = rows.value[Math.max(0, index - 100)].timestamp
  }
  selectionPinned.value = true
  selectedTime.value = timestamp
}

function connect(clearHistory = false) {
  if (IS_LIVE && !liveOpen.value) return
  clearTimeout(retry)
  socket?.close()
  if (clearHistory) setRows([])
  loading.value = !rows.value.length
  error.value = ''
  socketStatus.value = 'Connecting'
  const connection = new WebSocket(liveSocketUrl(location.href, {
    symbol: symbol.value,
    interval: interval.value,
    session: session.value,
    refresh: cadence.value,
    sandbox: sandbox.value,
  }))
  socket = connection
  connection.onopen = () => {
    if (socket === connection) socketStatus.value = 'Connected'
  }
  connection.onmessage = ({ data }) => {
    if (socket !== connection) return
    const message = JSON.parse(data)
    if (message.symbol !== symbol.value || message.interval !== interval.value) return
    source.value = message.source
    feedStatus.value = message.feed_status
    barsStatus.value = message.bars_status ?? {}
    scheduled.value = message.scheduled_session
    latestMinute.value = message.latest_minute
    sourceTime.value = message.latest_source_ms
    if (message.type === 'snapshot' || message.candles.length || message.removed.length) {
      const changed = message.candles.map(({ candle, ...status }) => ({ ...candle, ...status }))
      setRows(mergeCandleDelta(message.type === 'snapshot' ? [] : rows.value, changed, message.removed))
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

function changeSession(next) {
  session.value = next
  connect(true)
}

let lastRouteHref = location.href

function selectSymbol(next) {
  if (portfolioLocked.value) return
  if (symbol.value === next) return
  const nextHref = withSymbolHref(location.href, next)
  if (!nextHref) return
  symbol.value = next
  symbolNotice.value = ''
  history.replaceState(history.state, '', nextHref)
  lastRouteHref = location.href
  sourceTime.value = null
  feedStatus.value = 'connecting'
  barsStatus.value = {}
  indicators.value = { series: [], crossovers: [] }
  connect(true)
}

watch(symbol, next => { if (!IS_LIVE && !popout.value) announceChart(next, localStorage) })

function handlePopstate() {
  const previousHref = lastRouteHref
  const currentHref = location.href
  lastRouteHref = currentHref
  if (isHashOnlyNavigation(previousHref, currentHref)) return
  const next = parseRoute(currentHref)
  const previousView = route.value.view
  const previousSandbox = route.value.sandbox
  const previousPopout = route.value.popout
  route.value = next
  symbolNotice.value = next.symbolNotice || ''
  if (next.env !== PAGE_ENVIRONMENT || next.view !== previousView || next.sandbox !== previousSandbox || next.popout !== previousPopout) {
    location.reload()
    return
  }
  if (next.view === 'live' && !portfolioLocked.value) {
    const prevHasSession = new URL(previousHref).searchParams.has('session')
    const nextHasSession = new URL(currentHref).searchParams.has('session')
    const nextSession = (prevHasSession || nextHasSession) ? next.session : session.value
    if (next.symbol !== symbol.value || nextSession !== session.value) {
      symbol.value = next.symbol
      session.value = nextSession
      sourceTime.value = null
      feedStatus.value = 'connecting'
      barsStatus.value = {}
      indicators.value = { series: [], crossovers: [] }
      connect(true)
    }
  }
}

function chartLink({ paperFeed = false, regular = false } = {}) {
  return chartHref({ symbol: symbol.value, paperFeed, regular })
}

async function refreshHistory() {
  refreshing.value = true
  try {
    await postJson('/api/history/refresh?' + new URLSearchParams({ symbol: symbol.value, paper: sandbox.value }), {})
    connect()
  } catch (cause) {
    error.value = cause.message
  } finally {
    refreshing.value = false
  }
}

function loadHistory() {
  connect()
}

function changeInterval(next) {
  if (intervalLocked.value || interval.value === next) return
  interval.value = next
  if (!replay.value) connect(true)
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

function selectPortfolio(id, { persist = true } = {}) {
  if (portfolioLocked.value || !portfolios.value.some(item => item.id === id)) return
  if (side.value === 'analysis') closeSide()
  portfolioId.value = id
  if (persist) localStorage.setItem(portfolioKey(profileId.value), id)
}

function selectProfile(id, { persist = true } = {}) {
  if (portfolioLocked.value || !workspace.value?.profiles.some(item => item.id === id)) return
  profileId.value = id
  if (persist) localStorage.setItem(PROFILE_KEY, id)
  if (IS_LIVE) return       // no paper portfolio to choose
  if (workspace.value.portfolio_profile_id !== id) {
    portfolioId.value = null
    refreshWorkspace()
    return
  }
  const preferred = localStorage.getItem(portfolioKey(id))
  const next = portfolios.value.find(item => item.id === preferred) ?? portfolios.value[0]
  if (next) selectPortfolio(next.id, { persist })
}

async function refreshWorkspace({ profile: nextProfile, portfolio: nextPortfolio } = {}) {
  workspaceRead?.abort()
  const pending = new AbortController()
  workspaceRead = pending
  try {
    const scope = nextProfile || profileId.value
    const query = scope ? '?profile_id=' + encodeURIComponent(scope) : ''
    const next = await requestJson('/api/workspace' + query, { signal: pending.signal })
    if (pending.signal.aborted) return
    workspace.value = next
    workspaceError.value = ''
    workspaceCheckedAtMs.value = Date.now()
    if (nextProfile || !profile.value) selectProfile(nextProfile ?? next.portfolio_profile_id ?? resolveActiveProfile({
      profiles: next.profiles, account: account.value, defaultId: next.default_profile_id }).profileId)
    else if (!portfolio.value && !IS_LIVE) selectProfile(profileId.value)
    if (nextPortfolio) selectPortfolio(nextPortfolio)
  } catch (cause) {
    if (!pending.signal.aborted) workspaceError.value = cause.message
  } finally {
    if (workspaceRead === pending) workspaceRead = undefined
  }
}

function chartSelection(timestamp) {
  if (!timestamp || (replay.value ? !replayContext.value : !portfolio.value)) return null
  const { symbol: replaySymbol, start, cursor, through_id, book: replayBook } = replayContext.value ?? {}
  return {
    symbol: replaySymbol ?? symbol.value, interval: interval.value, timestamp,
    range_start: rangeStart(timestamp), ...smaWindows.value,
    ...(replay.value ? { replay: { start, cursor, through_id, book: replayBook } } : { book: portfolioId.value, chart_session: session.value }),
  }
}

let chartRevision = 0
const chatCandle = computed(() => selected.value?.ended ? selected.value : chartRows.value.findLast(row => row.ended))
watch(() => JSON.stringify([
  symbol.value, session.value, interval.value, range.value, chartStart.value, selectedTime.value,
  chatCandle.value, replayContext.value?.cursor, replayContext.value?.start, replayContext.value?.symbol,
  replayContext.value?.through_id, replayContext.value?.book, portfolioId.value, smaWindows.value,
]), () => {
  chartRevision += 1
  chartDecision.value?.clearChatAssessment()
}, { flush: 'sync' })

const chatHasChart = computed(() => !IS_LIVE && !sandbox.value && !popout.value && (liveView.value || replay.value))
function currentChatChart() {
  if (!chatHasChart.value) return { selection: null }
  const selection = chartSelection(chatCandle.value?.timestamp)
  return { selection, revision: chartRevision, view: JSON.stringify(chart.value?.visibleRange() ?? null) }
}

function applyChatAssessment(request, frozen, result) {
  const current = currentChatChart()
  const { snapshot } = frozen
  if (request.revision !== current.revision || request.view !== current.view ||
      !current.selection || result.facts?.symbol !== current.selection.symbol ||
      result.facts?.candle_timestamp !== current.selection.timestamp ||
      result.snapshot_id !== snapshot.id || result.capture?.snapshot_id !== snapshot.id) return false
  return chartDecision.value?.showChatAssessment(frozen, result) ?? false
}

const chatPanel = ref(null)
provide(explainInChatKey, async question => {
  if (!profile.value || !chatPanel.value) return
  await openSide('chat')
  chatPanel.value.explain(question, Boolean(account.value?.id && account.value.id === profileId.value))
})
const askKeyMissing = ref(false)
const assessmentScope = computed(() => `${profileId.value || 'default'}:${replay.value ? 'replay' : 'live'}`)
const comparing = ref(false)
const askBlocked = computed(() => IS_LIVE ? 'Chart questions are available in PAPER.' : askBlockedReason({ busy: decisionBusy.value, replay: replay.value,
  replayContext: replayContext.value, portfolio: portfolio.value, candle: chatCandle.value, keyMissing: askKeyMissing.value }))
async function discussInChat(decision, summary) {
  if (!chatPanel.value) return
  await openSide('chat')
  chatPanel.value.discuss(decision, summary)
}
function openChatTicker(next, event) {
  // Plain clicks switch the live chart in place; other views (and modified clicks) follow the link.
  if (!liveView.value || popout.value || event?.button || event?.ctrlKey || event?.metaKey || event?.shiftKey) return
  event?.preventDefault()
  selectSymbol(next)
}
function chatAskShortcut(event) {
  if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.repeat) return
  // Alt+A stays out of text fields (macOS Option+A types a character there); Alt+C works anywhere.
  const typing = event.target?.closest?.('input, textarea, select, [contenteditable="true"]')
  if (event.code === 'KeyA' && !typing && !sandbox.value && !panelPopout.value && (liveView.value || replay.value) && !askBlocked.value) {
    event.preventDefault()
    askAboutChart()
  } else if (event.code === 'KeyC' && chatReady.value && !panelPopout.value) {
    event.preventDefault()
    openSide('chat')
  }
}
function askAboutChart() {
  const selection = chartSelection(chatCandle.value?.timestamp)
  if (!selection || askBlocked.value || !chartDecision.value) return
  chartRevision += 1
  chartDecision.value.ask(selection)
  if (!popout.value) openSide('analysis')
}

function pollWorkspace(every) {
  workspacePolling = setInterval(() => {
    if (!document.hidden && !workspaceRead) refreshWorkspace()
  }, every)
}
function startChart() {
  loadHistory()
  clock = setInterval(() => { now.value = Date.now() }, 1000)
}
function startLivePage() {
  if (!popout.value) pollWorkspace(liveView.value ? 5000 : 30_000)
  if (liveView.value) startChart()
}
function stopPage() {
  clearTimeout(retry)
  clearInterval(workspacePolling)
  if (liveView.value) clearInterval(clock)
  indicatorPending?.abort()
  const connection = socket
  socket = undefined
  connection?.close()
}

watch(liveOpen, open => open ? startLivePage() : stopPage())
watch(chatReady, ready => { if (!ready && side.value === 'chat') side.value = '' })

onMounted(() => {
  window.addEventListener('popstate', handlePopstate)
  window.addEventListener('keydown', chatAskShortcut)
  window.addEventListener('keydown', focusTickerSearch)
  window.addEventListener('storage', onStorage)
  window.addEventListener('message', onWindowMessage)
  window.addEventListener('focus', readMainWindow)
  window.addEventListener('pageshow', onPageShow)
  if (IS_LIVE) {
    document.title = 'LIVE · Bullward'
    document.documentElement.dataset.environment = LIVE
  }
  if (popout.value) readMainWindow()
  else announceEnvironment(localStorage, PAGE_ENVIRONMENT)
  // Workspace first: every page needs it. Account and preferences follow and only refine the choice.
  refreshWorkspace().finally(() => {
    if (accountReads.signal.aborted) return
    refreshPreferences()
    refreshMarketsOverview()
    refreshAccount().then(() => {
      if (accountReads.signal.aborted) return
      // A tab with no stored profile choice opens the signed-in account instead of the default profile.
      if (!storedProfileAtStart && account.value && workspace.value?.profiles.some(item => item.id === account.value.id)) {
        selectProfile(account.value.id)
      }
    })
  })
  if (workspacePolled.value) pollWorkspace(5000)
  if (!popout.value && !IS_LIVE) {
    telemetryPoller = createEngineTelemetryPoller({
      onUpdate: (next) => { engineTelemetry.value = next },
      baseIntervalMs: technical.value ? TECHNICAL_POLL_MS : DEFAULT_POLL_MS,
    })
    telemetryPoller.start()
    document.addEventListener('visibilitychange', onTelemetryVisibility)
    window.addEventListener('online', onTelemetryOnline)
  }
  if (popout.value) {
    const saved = readPopoutSnapshot()
    if (saved.range in ranges) range.value = saved.range
    if (saved.interval in intervals) interval.value = saved.interval
    if (saved.enabledIndicators) enabledIndicators.value = { ...enabledIndicators.value, ...saved.enabledIndicators }
    if (replay.value) {
      setRows(saved.rows || [])
      replayContext.value = saved.context || null
      indicators.value = saved.indicators || { series: [], crossovers: [] }
      selectedTime.value = saved.selected || ''
      loading.value = false
      return
    }
  }
  if (!liveView.value || popout.value === 'order' || listPopout.value) {
    loading.value = false
    if (!popout.value) clock = setInterval(() => { now.value = Date.now() }, 5000)
    return
  }
  if (!IS_LIVE) startChart()        // a LIVE chart starts once its page is open (liveOpen)
})
onBeforeUnmount(() => {
  window.removeEventListener('popstate', handlePopstate)
  window.removeEventListener('keydown', chatAskShortcut)
  window.removeEventListener('keydown', focusTickerSearch)
  window.removeEventListener('storage', onStorage)
  window.removeEventListener('message', onWindowMessage)
  window.removeEventListener('focus', readMainWindow)
  window.removeEventListener('pageshow', onPageShow)
  document.removeEventListener('visibilitychange', onTelemetryVisibility)
  window.removeEventListener('online', onTelemetryOnline)
  telemetryPoller?.dispose()
  stopPage()
  clearInterval(clock)
  accountReads.abort()
  workspaceRead?.abort()
})
</script>

<template>
  <LiveBar v-if="IS_LIVE" :ready="access === 'ok'" :profile="profileId" @session-lost="refreshAccount" />
  <p v-if="environmentMismatch" class="env-mismatch" role="status" data-testid="environment-mismatch">This window stays in {{ PAGE_ENVIRONMENT === LIVE ? 'LIVE' : 'PAPER' }}. The main window now shows {{ mainWindow === LIVE ? 'LIVE' : 'PAPER' }}.</p>
  <p v-if="liveDanger" class="live-danger-banner" role="alert" data-testid="paper-live-danger"><strong>LIVE · real accounts</strong><span :title="liveDanger">{{ liveDanger }}</span><a v-for="[label, href] in liveDangerLinks" :key="label" :href="href">{{ label }}</a></p>
  <header v-if="!popout" class="app-header">
    <div class="header-start">
      <button ref="menuButton" type="button" class="menu-button" aria-label="Open menu" title="Menu"
              aria-controls="nav-drawer" :aria-expanded="drawerOpen" @click="drawerOpen = !drawerOpen">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
      </button>
      <a class="brand" :href="dashboardHref" aria-label="Bullward home" :title="IS_LIVE ? 'Accounts' : 'Dashboard'"><span class="brand-mark" aria-hidden="true">I↗</span></a>
      <EnvironmentSwitch :env="PAGE_ENVIRONMENT" :disabled="switchBlocked" @switch="switchEnvironment" />
    </div>
    <nav aria-label="Workspace">
      <a v-for="item in navItems" :key="item.view" :href="item.href" :aria-current="view === item.view && !invalidRoute ? 'page' : undefined">{{ item.label }}</a>
      <MarketsMenu v-if="!IS_LIVE" :current-view="view" :overview="marketsOverview" />
      <div class="header-actions">
        <a v-if="!IS_LIVE" class="paper-nav" :href="paperHref" :aria-current="paper ? 'page' : undefined">Paper portfolios</a>
        <EngineStatus
          v-if="!IS_LIVE"
          :telemetry="engineTelemetry"
          :now="now"
          :automation-running-locally="automationActive"
          :workspace-fresh="workspacePolled && !!workspace"
          :workspace-checked-at-ms="workspaceCheckedAtMs"
          :workspace-error="workspaceError"
          :selected-portfolio-name="portfolio?.name || ''"
          :selected-portfolio-automation="portfolio?.automation"
          :selected-portfolio-automated-symbols="portfolio ? (portfolio.automated_symbols ?? []) : null"
          @refresh="refreshEngineTelemetry"
        />
        <a v-if="paperAutomationRuns" class="paper-running" :href="paperAutomationHref" title="Opens Paper Trade automation in PAPER" data-testid="paper-running">Paper automation running</a>
        <button class="theme-toggle" :aria-label="dark ? 'Light mode' : 'Dark mode'" :title="dark ? 'Switch to light mode' : 'Switch to dark mode'" @click="dark = !dark">
          <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <g v-if="dark"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M19 5l-1.5 1.5m-11 11L5 19"/></g>
            <path v-else d="M20.5 14.1A8.8 8.8 0 0 1 9.9 3.5a8.8 8.8 0 1 0 10.6 10.6Z"/>
          </svg>
        </button>
        <a class="profile-button" :class="{ 'signed-in': account && account.id === profile?.id, protected: profile?.has_credentials }"
           :href="profileHref" aria-label="User accounts"
           :title="profile?.name || 'User accounts'" :aria-current="profilePage ? 'page' : undefined">
          <span class="profile-avatar" aria-hidden="true">{{ profile?.avatar || '👤' }}</span>
        </a>
      </div>
    </nav>
  </header>
  <MarketNotice v-if="!popout" />
  <NavDrawer v-if="!popout && !accountScreen" :open="drawerOpen" :view="view" :invalid-route="invalidRoute" :nav-items="navItems" :market-items="marketItems" :settings-items="settingsItems"
             :profile="profile" :profiles="workspace?.profiles ?? []" :account="account" :portfolio="portfolio" :portfolios="portfolios" :portfolio-locked="portfolioLocked"
             :profile-href="profileHref" :paper-href="paperHref" :dark="dark" :tape="tapeOn"
             @close="closeDrawer" @select-portfolio="selectPortfolio" @select-profile="selectProfile" @sign-out="signOutAccount"
             @toggle-dark="dark = !dark" @toggle-tape="tapeOn = !tapeOn" @open-demo="emit('open-demo')" />
  <TickerTape v-if="tapeShown" :holdings="portfolio?.position_details ?? []" />
  <FillAlerts v-if="!IS_LIVE && profile && !popout && !accountScreen" :key="profile.id" :profile="profile.id" :portfolios="portfolios" :desk="desk"/>
  <WelcomeBack v-if="!IS_LIVE && profile && !popout && !accountScreen" :key="'welcome-' + profile.id" :profile="profile.id" :portfolios="portfolios"/>
  <OnboardingWizard v-if="accountScreen === 'onboarding'" :key="'onboarding-' + profile.id" :profile="profile"
                    :preferences="activePreferences" :editing="Boolean(activePreferences?.updated_at)" :dark="dark"
                    @saved="onboardingSaved" @skip="skipOnboarding" @toggle-dark="dark = !dark" />
  <AuthScreen v-else-if="accountScreen" :mode="accountScreen" :target="authTarget" :local-profiles="localProfiles"
              :account="account" :current-profile="profile" :dark="dark" @authenticated="authenticated" @mode="changeAuthMode"
              @use-profile="useProfile" @cancel="leaveAccountScreen" @toggle-dark="dark = !dark" @open-demo="emit('open-demo', accountScreen)" />
  <main v-else-if="ACCOUNT_VIEWS.includes(view)" role="status">Loading account…</main>
  <main v-else-if="otherEnvironment">
    <p class="env-note" data-testid="environment-note"><span><strong>{{ otherEnvironment === PAPER ? 'Paper only.' : 'LIVE only.' }}</strong>{{ pageLabel }} {{ otherEnvironment === PAPER ? 'works with simulated money.' : 'shows your real accounts.' }}</span>
      <button type="button" :disabled="switchBlocked" @click="switchEnvironment(otherEnvironment)">Switch to {{ otherEnvironment === PAPER ? 'PAPER' : 'LIVE' }}</button></p>
  </main>
  <LiveGate v-else-if="liveGated" :access="access" :profile="profile" :account="account" :error="workspaceError" :popout="Boolean(popout)" :disabled="switchBlocked" @paper="switchEnvironment(PAPER)" @use-account="selectProfile" />
  <main v-else-if="view === 'accounts'">
    <p v-if="invalidRoute" class="notice route-notice" role="status">{{ invalidRoute }}</p>
    <LiveAccounts :key="account.id" :profile="profile" :session="liveSession" @order-busy="orderBusy = $event" @session-lost="refreshAccount" />
  </main>
  <main v-else-if="view === 'live-automation'">
    <LiveAutomation :key="account.id" :profile="profile.id" @session-lost="refreshAccount" />
  </main>
  <main v-else-if="!authLoaded && profile?.has_credentials" role="status">Checking session…</main>
  <main v-else-if="desk || listsPage" :class="panelPopout ? `panel-popout popout-${popout}` : ''">
    <p v-if="workspaceError" role="alert">{{ workspaceError }}</p>
    <Watchlists v-if="listsPage && profile" :key="profile.id" :profile="profile" :portfolios="portfolios" @session-lost="refreshAccount"/>
    <AutomationDesk v-if="desk && portfolio" :key="profile.id" :profile="profile" :portfolio="portfolio" :portfolios="portfolios" :section="popout || ''"
                    :preferred-horizon="automationHorizon(activePreferences)" :preferred-risk-percent="activePreferences?.completed ? activePreferences.default_risk_percent : null"
                    @select="selectPortfolio" @changed="refreshWorkspace()" @busy="automationBusy = $event"/>
    <p v-else-if="desk && !workspaceError" role="status">Loading workspace…</p>
  </main>
  <main v-else-if="guidedPage">
    <p v-if="workspaceError" role="alert">{{ workspaceError }}</p>
    <div class="page-heading">
      <div><span class="eyebrow">Paper money · Long-term</span><h1>Guided Investing</h1>
        <p>Choose a mix of index funds and bonds. This page shows when it needs attention, and you approve every trade.</p></div>
      <PortfolioSwitcher v-if="portfolio" class="book-picker portfolio-picker"
                         :portfolios="portfolios" :model-value="portfolio.id" :disabled="portfolioLocked"
                         @change="selectPortfolio" />
    </div>
    <GuidedInvesting v-if="portfolio" :key="profile.id" :portfolio="portfolio" :is-live="IS_LIVE"
                     :preferred-tier="activePreferences?.completed ? recommendedGuidedTier(activePreferences) : null" @changed="refreshWorkspace()" />
    <p v-else-if="!workspaceError" role="status">Loading workspace…</p>
  </main>
  <main v-else-if="performancePage">
    <p v-if="workspaceError" role="alert">{{ workspaceError }}</p>
    <PerformancePage v-if="profile" :key="profile.id" :profile="profile" @select="selectPortfolio" />
    <p v-else-if="!workspaceError" role="status">Loading workspace…</p>
  </main>
  <main v-else-if="dashboard || technical">
    <p v-if="invalidRoute" class="notice route-notice" role="status">{{ invalidRoute }} <a :href="dashboardHref">Open Dashboard</a></p>
    <p v-if="workspaceError" role="alert">Workspace unavailable. {{ workspaceError }} <button @click="refreshWorkspace()">Retry</button></p>
    <Overview :holdings="workspace?.holdings" :technical="technical" :market="workspace?.market" :profile="profile" :portfolios="portfolios"
              :current-portfolio-id="portfolioId" :preferred-symbols="dashboardSymbols(activePreferences)" :preferences="activePreferences"
              :sessions="sessions" :labels="feedLabels" :resume="!!restored" :engine-telemetry="engineTelemetry" :symbol="symbol"
              @select="selectPortfolio" @refresh-telemetry="refreshEngineTelemetry" />
    <WatchlistScanner v-if="dashboard && profile" :profile="profile.id" :book="portfolioId" />
  </main>
  <main v-else-if="voice"><DecisionVoice /></main>
  <main v-else-if="backtest"><Backtest /></main>
  <main v-else-if="labView">
    <p v-if="workspaceError" role="alert">{{ workspaceError }}</p>
    <AutomationLab v-if="profile" :key="profile.id" :profile="profile" />
    <p v-else-if="!workspaceError" role="status">Loading workspace…</p>
  </main>
  <main v-else-if="multiAssetView">
    <p v-if="workspaceError" role="alert">{{ workspaceError }}</p>
    <CryptoWorkspace v-if="cryptoView && profile" :key="profile.id" :profile="profile" @changed="refreshMarketsOverview()" />
    <EventsWorkspace v-else-if="eventsView && profile" :key="profile.id" :profile="profile" @changed="refreshMarketsOverview()" />
    <FuturesWorkspace v-else-if="futuresView && profile" :key="profile.id" :profile="profile" @changed="refreshMarketsOverview()" />
    <ForexWorkspace v-else-if="forexView && profile" :key="profile.id" :profile="profile" @changed="refreshMarketsOverview()" />
    <FixedIncomeWorkspace v-else-if="fixedIncomeView && profile" :key="profile.id" :profile="profile" @changed="refreshMarketsOverview()" />
    <p v-else-if="!workspaceError" role="status">Loading workspace…</p>
  </main>
  <main v-else-if="analyzerView"><Analyzer :portfolio="portfolio" :portfolios="portfolios" :preferred-horizon="analyzerHorizon(activePreferences)" :initial-symbol="route.symbol" @select="selectPortfolio" /></main>
  <main v-else-if="profilePage || paper">
    <ProfileSettings v-if="profilePage && profile" :profile="profile" :profiles="workspace.profiles" :account="account" :portfolios="portfolios"
                     :preferences="activePreferences" :locked="portfolioLocked"
                     @select="selectProfile" @changed="refreshWorkspace({ profile: $event })" @sign-out="signOutAccount" />
    <PaperPortfolios v-if="paper && profile && portfolio" :key="profile.id" :profile="profile"
                     :portfolio="portfolio" :portfolios="portfolios" @select="selectPortfolio"
                     @changed="refreshWorkspace({ portfolio: $event })" @ordered="refreshWorkspace()" @session-lost="refreshAccount" />
    <p v-if="workspaceError" role="alert">{{ workspaceError }} <button @click="refreshWorkspace()">Retry</button></p>
    <p v-else-if="!profile || (paper && !portfolio)" role="status">Loading workspace…</p>
  </main>
  <main v-else-if="listPopout" class="panel-popout">
    <ListPopout v-if="profile && portfolio" :key="profile.id" :panel="popout" :list="route.list" :profile="profile" :portfolio="portfolio" :market="marketPhase" />
    <p v-else role="status">{{ workspaceError || 'Loading workspace…' }}</p>
  </main>
  <main v-else :class="popout === 'order' ? 'panel-popout popout-order' : popout ? `popout popout-${popout}` : ''">
    <p v-if="symbolNotice && !popout" class="notice route-notice" role="status">{{ symbolNotice }}</p>
    <div class="page-heading">
      <div><p class="eyebrow">MARKET RESEARCH</p><h1>{{ replay ? 'Replay' : sandbox ? 'PaperTrade chart' : 'Price & volume' }}</h1>
        <span v-if="!replay && !sandbox && portfolio" class="auto-label"
              :class="{running: chartAutomation === 'On'}">
          (AUTO TRADING) · {{ chartAutomation }}
        </span>
      </div>
      <PortfolioSwitcher v-if="!sandbox && !replay && !popout && portfolio" class="book-picker portfolio-picker"
                         :portfolios="portfolios" :model-value="portfolio.id" :disabled="portfolioLocked"
                         @change="selectPortfolio" />
      <p v-else-if="!replay && !popout && workspaceError" role="alert">
        {{ workspaceError }} <button @click="refreshWorkspace()">Retry</button>
      </p>
    </div>
    <div v-if="!replay && (!popout || popout === 'chart')" class="market-session">
      <div>
        <strong>{{ sandbox ? 'PaperTrade sandbox' : 'Production data' }}</strong>
        <small v-if="sandbox">May be delayed or synthetic. Chart only. No account or order changes.</small>
        <small v-if="!IS_LIVE"><a :href="chartLink({ paperFeed: !sandbox })">{{ sandbox ? 'View production chart' : 'Open PaperTrade chart' }}</a></small>
      </div>
      <StockSearch v-if="!rows.length || error" :symbol="symbol" :disabled="portfolioLocked"
                   :sessions="chartSessions" :session="session" @session="changeSession" @select="selectSymbol" />
      <div role="status">
        <strong>{{ symbol }} · {{ source }}</strong>
        <span v-if="latest"> · {{ rows.length.toLocaleString() }} candles</span>
        · <span class="market-state" :class="chartStatus.state">{{ chartStatus.text }}</span>
        <span v-if="!sandbox && countdown" aria-live="off" data-testid="market-countdown"> · {{ countdown.text }}</span>
        <span v-if="latest"> · Latest {{ utcDate(latest.timestamp) }} {{ utcTime(latest.timestamp) }} UTC</span>
        <small v-if="sandbox">{{ historyStatus }} · Completed minutes refresh about once a minute while open.</small>
        <small v-else>{{ historyStatus }}<template v-if="!sandbox"> · {{ feedStatus === 'live' ? 'Snapshot polling active' : 'Live snapshots unavailable' }}
          <template v-if="latest && feedStatus !== 'live'"> · Showing saved history</template></template>
        </small>
        <small v-if="session !== 'RTH'">Daily bars are grouped by session. <a v-if="!sandbox" :href="chartLink({ regular: true })">Regular chart{{ IS_LIVE ? '' : ' with paper automation' }}</a></small>
        <a v-if="!sandbox && !IS_LIVE" :href="routeHref('automation', { symbol })">Automate {{ symbol }} or multiple stocks</a>
      </div>
      <a v-if="!sandbox && !popout && portfolio" href="#manual-order">Paper order</a>
      <button :disabled="refreshing" @click="refreshHistory">Refresh Webull</button>
    </div>
    <ChartTimeControls v-if="!popout && !rows.length" class="panel chart-time-standalone"
                       position="above" :presets="ranges" :range="range" :intervals="intervals"
                       :interval="interval" :interval-locked="intervalLocked"
                       @range="changeRange" @interval="changeInterval" />
    <ReplayControls v-if="replay && !popout" ref="replayControls" :interval="interval"
                    :automation-active="automationActive" :automation-busy="automationBusy"
                    @frame="setRows($event.map(({ candle, ...status }) => ({ ...candle, ...status })))"
                    @playing="playing = $event" @context="replayContext = $event" @ready="replayReady = $event" @busy="replayBusy = $event" />
    <p v-if="!IS_LIVE && !sandbox && !popout && !rows.length && askBlocked" class="muted" data-testid="ask-blocked">Ask about chart · {{ askBlocked }}</p>
    <div class="analysis-grid" :class="{ 'has-viewer': showViewer }">
      <ChartPositions v-if="showViewer" :key="profile.id" :profile="profile" :portfolio="portfolio"
                      :symbol="symbol" :disabled="portfolioLocked" :market="marketPhase" @select="selectSymbol" @pop="openListPopout" />
      <section v-if="loading || (!replay && !rows.length && !error && historyStatus === 'Checking Webull history')" class="notice" role="status">Loading candles…</section>
      <section v-else-if="error" class="notice error" role="alert"><h2>Unable to load history</h2><p>{{ error }}</p><p v-if="popout"><a :href="popoutReturnHref">Return to workstation</a></p><button @click="loadHistory">Retry</button></section>
      <section v-else-if="popout === 'quote' && (replay || sandbox)" class="notice" role="status"><h2>Live quote pop-out unavailable here</h2><p>The quote summary panel is available on the production chart.</p><p><a :href="popoutReturnHref">Return to {{ replay ? 'Replay' : 'PaperTrade chart' }}</a></p></section>
      <section v-else-if="!rows.length && !replay" class="notice" role="status"><h2>No candles available for {{ symbol }}</h2><p>{{ historyStatus }}. Saved candles appear here when available.</p><p v-if="popout"><a :href="popoutReturnHref">Open full chart</a></p><button @click="loadHistory">Reload history</button></section>
      <section v-else-if="!rows.length && replay && popout" class="notice" role="status"><h2>No replay data loaded in this pop-out</h2><p>Open a replay pop-out from an active Replay view to inspect candles here.</p><p><a :href="popoutReturnHref">Open Replay</a></p></section>
      <template v-else-if="rows.length">
        <section v-if="!popout || popout === 'chart'" class="panel chart-panel" aria-label="Price chart">
          <div class="panel-heading">
            <StockSearch v-if="!replay" :symbol="symbol" :disabled="portfolioLocked"
                         :sessions="chartSessions" :session="session" @session="changeSession" @select="selectSymbol" />
            <p v-if="replay && replayContext?.end" class="replay-range">
              <span aria-hidden="true">▶︎</span> Replay of <time :datetime="replayContext.start">{{ utcDate(replayContext.start) }}</time>
              – <time :datetime="replayContext.end">{{ utcDate(replayContext.end) }}</time> UTC
            </p>
            <p v-else-if="replay">▶︎ Replay</p>
            <p v-else-if="sandbox">Webull PaperTrade · Sandbox prices may be delayed or synthetic</p>
            <div class="chart-actions">
              <button v-if="!sandbox && !popout" @click="openSide('chat')">{{ IS_LIVE ? 'Chat' : 'Chart chat' }}</button>
              <button v-if="!sandbox && !IS_LIVE" :disabled="!!askBlocked" aria-controls="chart-decision" aria-keyshortcuts="Alt+A"
                      :title="askBlocked || 'Ask about chart (Alt+A)'" @click="askAboutChart"><span class="ai-star" role="img" aria-label="AI-powered" title="AI-powered"></span> Ask about chart</button>
              <small v-if="!sandbox && !IS_LIVE && askBlocked" data-testid="ask-blocked">{{ askBlocked }}</small>
              <WatchButton v-if="!replay && !sandbox && !popout && profile" :key="profile.id" :profile="profile" :symbol="symbol" />
              <button v-if="!replay && !sandbox" type="button" data-testid="compare-toggle" title="Compare with the S&amp;P 500 and other indexes" :aria-pressed="comparing" @click="comparing = !comparing">Compare</button>
              <ChartEngineSwitch />
              <span class="interval">{{ intervals[interval] }} · UTC</span><button class="quiet" aria-label="Pop out chart" title="Pop out chart" @click="openPanel('chart')">↗</button><button class="quiet" @click="chart?.resetView()">Reset view</button></div>
          </div>
          <ComparePanel v-if="comparing && !replay && !sandbox" :symbol="symbol" :profile="profile" @close="comparing = false" />
          <ChartTimeControls position="above" :presets="ranges" :range="range" :intervals="intervals"
                             :interval="interval" :interval-locked="intervalLocked"
                             @range="changeRange" @interval="changeInterval">
            <details class="chart-indicators">
              <summary>Indicators</summary>
              <div class="chart-indicator-options" role="group" aria-label="Indicator visibility">
                <button v-for="(label, type) in indicatorTypes" :key="type" type="button"
                        :title="'Toggle ' + label"
                        :aria-pressed="enabledIndicators[type]"
                        @click="enabledIndicators[type] = !enabledIndicators[type]">{{ label }}</button>
                <button type="button" class="marker-toggle" :aria-pressed="showSmaMarkers"
                        @click="showSmaMarkers = !showSmaMarkers">{{ showSmaMarkers ? 'Hide SMA markers' : 'Show SMA markers' }}</button>
              </div>
            </details>
            <span v-if="!replay" title="Age of the latest recorded trade or start of the latest available minute. Quiet markets and closed sessions can increase this age.">
              <template v-if="sourceTime">Last trade {{sourceAge}}</template>
              <template v-else-if="latestMinute">Latest minute started {{Math.max(0,Math.floor((now-Date.parse(latestMinute))/1000))}}s ago</template>
              <template v-else>Data age unknown</template>
            </span>
            <label v-if="!replay" class="chart-interval" title="Target chart refresh. Real-time polls about once per second. Provider delays and completed bars can be slower.">Refresh
              <select v-model.number="cadence" @change="changeCadence">
                <option v-for="s in [1,2,3,5,10,15]" :key="s" :value="s">{{s===1?'Real-time (~1s)':s+' seconds'}}</option>
              </select>
            </label>
          </ChartTimeControls>
          <TradingChart ref="chart" :rows="chartRows" :selected="selectionPinned ? selectedTime : ''" :indicators="chartIndicators"
                        :conflate="true" :has-older="chartStartIndex > 0" @older="loadOlder"
                        :show-sma-markers="showSmaMarkers" :lookback="ranges[range].seconds"
                        :symbol="replay ? '' : symbol" :book="chartBook" :book-name="chartPortfolio?.name ?? ''" :automation-book="chartPortfolio?.id ?? null" :tradable="chartTradable"
                        :details="chartPortfolio?.position_details ?? []" :market="marketPhase" :drawing-key="replay ? '' : symbol"
                        @ordered="refreshWorkspace()"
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
        <aside id="candle-inspector" v-if="selected && (!popout || popout === 'inspector')" class="panel inspector" aria-labelledby="inspector-title">
          <StockSummary v-if="!replay" :market="marketPhase" :key="symbol" :symbol="symbol" :paper="sandbox">
            <button class="quiet" aria-label="Pop out inspector" title="Pop out inspector" @click="openPanel('inspector')">↗</button>
          </StockSummary>
          <button v-else class="quiet" aria-label="Pop out inspector" title="Pop out inspector" @click="openPanel('inspector')">↗</button>
          <section v-if="stats" class="range-stats">
            <h3>Range summary · {{ range }}</h3>
            <small>{{ utcDate(stats.start) }} {{ utcTime(stats.start) }} – {{ utcDate(stats.end) }} {{ utcTime(stats.end) }} UTC</small>
            <dl class="price-grid">
              <div><dt>Low</dt><dd>{{ Number.isFinite(stats.low) ? price(stats.low) : '—' }}</dd></div>
              <div><dt>High</dt><dd>{{ Number.isFinite(stats.high) ? price(stats.high) : '—' }}</dd></div>
              <div><dt>Open</dt><dd>{{ price(stats.open) }}</dd></div>
              <div><dt>Last close</dt><dd>{{ price(stats.close) }}</dd></div>
            </dl>
            <strong>Volume · {{ count(stats.volume) }}</strong>
            <small>Available chart candles{{ stats.partial ? ' · Missing volume excluded' : '' }}</small>
          </section>
          <details class="candle-details" open>
          <summary>Candle inspector &amp; volume</summary><h2 id="inspector-title">{{ sandbox ? "PaperTrade · " : "" }}{{ utcDate(selected.timestamp) }}</h2>
          <label for="candle-time">Candle start · UTC</label>
          <select id="candle-time" :value="selectedTime" @change="selectCandle($event.target.value)">
            <option v-if="selectedOutsidePage" :value="selectedTime">{{ utcDate(selectedTime) }} · {{ utcTime(selectedTime) }} UTC</option>
            <option v-for="row in candlePageRows" :key="row.timestamp" v-memo="[row.timestamp]" :value="row.timestamp">{{ utcDate(row.timestamp) }} · {{ utcTime(row.timestamp) }} UTC</option>
          </select>
          <div v-if="replay && lastCandlePage" class="chart-actions candle-pages" aria-label="Candle pages">
            <button type="button" :disabled="currentCandlePage === lastCandlePage" @click="candlePage = currentCandlePage + 1">Older candles</button>
            <button type="button" :disabled="currentCandlePage === 0" @click="candlePage = currentCandlePage - 1">Newer candles</button>
            <small>Page {{ currentCandlePage + 1 }} of {{ lastCandlePage + 1 }}</small>
          </div>
          <dl class="price-grid"><div v-for="field in ['open', 'high', 'low', 'close']" :key="field"><dt>{{ field }}</dt><dd :data-testid="`selected-${field}`">{{ price(selected[field]) }}</dd></div></dl>
          <div class="volume-detail"><span class="label">Candle volume</span><strong data-testid="selected-volume">{{ count(selected.volume) }} <small v-if="selected.volume !== null">shares</small></strong></div>
          <p class="inspector-note">{{ selected.ended ? 'Interval ended' : 'Forming' }} · {{ selected.observed_minutes }} of {{ selected.expected_minutes }} minutes observed</p>
          <button v-if="!IS_LIVE && !sandbox && popout === 'inspector'" :disabled="!!askBlocked" aria-controls="chart-decision" aria-keyshortcuts="Alt+A"
                  :title="askBlocked || 'Ask about chart (Alt+A)'" @click="askAboutChart"><span class="ai-star" role="img" aria-label="AI-powered" title="AI-powered"></span> Ask about chart</button>
          <small v-if="!IS_LIVE && !sandbox && popout === 'inspector' && askBlocked" data-testid="ask-blocked">{{ askBlocked }}</small>
          <small v-else-if="!IS_LIVE && !sandbox && !selected.ended">Analysis uses the latest completed candle.</small>
          <dl v-if="selectedIndicators.length" class="indicator-values">
            <div v-for="item in selectedIndicators" :key="item.id">
              <dt>{{ item.name }}</dt><dd>{{ item.point?.value == null ? 'Unavailable' : price(item.point.value) }}<small v-if="item.point?.partial"> · partial session</small></dd>
            </div>
          </dl>
          </details>
        </aside>
      </template>
    </div>
    <section v-if="replay && rows.length && !loading && !error" class="panel data-panel" aria-labelledby="data-title">
      <div class="panel-heading"><h2 id="data-title">Candle data · {{ rows.length }} candles</h2><div class="chart-actions"><button :aria-expanded="candlesExpanded" aria-controls="candle-data" @click="candlesExpanded = !candlesExpanded">{{ candlesExpanded ? 'Show fewer candles' : 'Show more candles' }}</button></div></div>
      <div v-if="candlesExpanded" id="candle-data" class="table-scroll"><table><thead><tr><th scope="col">Start (UTC)</th><th scope="col">Open</th><th scope="col">High</th><th scope="col">Low</th><th scope="col">Close</th><th scope="col">Volume (shares)</th></tr></thead><tbody><tr v-for="row in candlePageRows" :key="row.timestamp" :class="{ selected: selectedTime === row.timestamp }"><th scope="row"><button class="time-button" :aria-pressed="selectedTime === row.timestamp" @click="selectCandle(row.timestamp)">{{ utcDate(row.timestamp) }} · {{ utcTime(row.timestamp) }}</button></th><td>{{ price(row.open) }}</td><td>{{ price(row.high) }}</td><td>{{ price(row.low) }}</td><td>{{ price(row.close) }}</td><td>{{ count(row.volume) }}</td></tr></tbody></table></div>
    </section>
    <div v-if="replay && !popout" id="replay-ledger"></div>
    <LiveChartTrade v-if="liveOpen && liveView && !popout" :key="profileId" :profile="profileId" :symbol="symbol" :session="liveSession" @busy="orderBusy = $event" @session-lost="refreshAccount" />
    <PaperAccount v-if="!IS_LIVE && !replay && !sandbox && (!popout || popout === 'order') && portfolio"
                  id="manual-order" :key="portfolio.id + orderSymbol" :locked="targetTicker !== orderSymbol" live orders-only :book="portfolio.id"
                  :venue="portfolio" :portfolios="portfolios" :portfolio-name="portfolio.name" :symbol="orderSymbol"
                  :market="marketPhase" :regular-session="marketPhase === 'RTH'"
                  @busy="orderBusy = $event"
                  @ordered="refreshWorkspace()" @select-symbol="!portfolioLocked && (orderSymbol = draft = $event)">
      <template #actions>
        <button v-if="!popout" type="button" class="quiet popout-button" aria-label="Pop out order ticket" title="Pop out order ticket" @click="openOrderPopout">↗</button>
      </template>
      <form class="term-context-bar" @submit.prevent="chooseOrderStock">
        <PortfolioSwitcher class="term-context-switch" label="Paper account" compact :portfolios="portfolios"
                           :model-value="portfolio.id" :disabled="portfolioLocked" @change="selectPortfolio" />
        <label>Stock ticker<input v-model="draft" maxlength="16" autocomplete="off" :disabled="portfolioLocked" @focus="$event.target.select()" /></label>
        <button v-if="!popout" type="button" :disabled="portfolioLocked || !stockSymbolPattern.test(targetTicker)" @click="showOrderChart">Show in chart</button>
        <small class="term-context-hint">{{ targetTicker !== orderSymbol ? 'Press Enter to select this order ticker.' : 'Active order ticker: ' + orderSymbol }}</small>
      </form>
    </PaperAccount>
    <PaperAutomation ref="paperPanel" v-if="!sandbox && !popout && (replay || (portfolio && !portfolio.webull && session === 'RTH'))" :key="replay ? 'replay' : portfolio.id"
                     :rows="rows" :symbol="replayContext?.symbol ?? symbol" :interval="interval"
                     :book="portfolio?.id" :portfolio-name="portfolio?.name"
                     :windows="smaWindows" :replay="replay" :replay-context="replayContext"
                     :replay-ready="replayReady" :range-start="rangeStart"
                     @active="automationActive = $event" @busy="automationBusy = $event"
                     @account-ready="replayControls?.enablePaperAccount()" />
    <section v-if="!replay && !sandbox" class="summary-grid" aria-label="Market feed">
      <div class="summary-card"><button class="quiet" @click="openPanel('quote')">Pop out quote ↗</button><span class="label">Instrument</span><strong>{{ symbol }}</strong><span class="muted">{{ intervals[interval] }} · {{ source }}</span></div>
      <div class="summary-card"><span class="label">Latest source observation</span><strong class="numeric">{{ sourceAge }}</strong><span v-if="sourceTime !== null" class="muted">{{ new Date(sourceTime).toISOString() }}</span></div>
      <div class="summary-card"><span class="label">Upstream feed</span><strong role="status">{{ socketStatus === 'Connected' ? feedLabels[feedStatus] : 'Status unavailable' }}</strong><span class="muted">Dashboard socket · {{ socketStatus }}</span></div>
    </section>
    <div class="assistant-pane" :class="{ 'side-open': side === 'analysis', 'chart-decision-active': !!popout }" @keydown.esc="closeSide">
      <button v-if="side === 'analysis'" class="close-side" @click="closeSide">Close analysis</button>
      <ChartDecision v-if="!sandbox && !IS_LIVE" :key="replay ? assessmentScope : assessmentScope + ':' + portfolio?.id + ':' + symbol" ref="chartDecision"
                     :history-scope="assessmentScope" :blocked-reason="askBlocked" @busy="decisionBusy = $event"
                     @ask-again="askAboutChart" @discuss="discussInChat" @key-status="askKeyMissing = !$event.openai" />
    </div>
    <footer class="attribution">TradingView Lightweight Charts™<br>Copyright (с) 2025 TradingView, Inc. <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">TradingView</a> · <a href="https://tradingview.github.io/lightweight-charts/docs" target="_blank" rel="noopener noreferrer">Chart documentation</a></footer>
  </main>
  <LiveExpiryAlerts v-if="liveOpen && !popout" :key="'expiry-' + profileId" :session="liveSession" @session-lost="refreshAccount" />
  <button v-if="chatReady && !panelPopout" class="chat-launch" aria-controls="chart-agent-chat" :aria-expanded="side === 'chat'"
          aria-label="Toggle chart chat" title="Open chat" @click="side === 'chat' ? closeSide() : openSide('chat')">
    <svg viewBox="0 0 32 32" width="30" height="30" fill="none" aria-hidden="true">
      <path d="M24 12v7a6 6 0 0 1-6 6h-7l-6 4 1-7a6 6 0 0 1-2-5v-5a6 6 0 0 1 6-6h6" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
      <path fill="currentColor" d="M24 1q1 6 7 7-6 1-7 7-1-6-7-7 6-1 7-7ZM14 11q1 4 5 5-4 1-5 5-1-4-5-5 4-1 5-5Z"/>
    </svg>
  </button>
  <div v-show="side === 'chat'" class="side-open chat-window" @keydown.esc="closeSide">
    <ChartAgentChat v-if="chatReady" ref="chatPanel" :key="profileId" :profile="profileId" :book="portfolio?.id" :portfolio-name="portfolio?.name" :ticker="!chatHasChart ? '' : replay ? replayContext?.symbol : symbol"
                    :visible="side === 'chat'" :explain-only="IS_LIVE" :paper="paperPanel?.state" :mode="!chatHasChart ? 'Workspace' : replay ? 'Replay' : 'Chart'"
                    :can-assess="chatHasChart && !!chatCandle" :current-chart="currentChatChart"
                    :apply-assessment="applyChatAssessment" @close="closeSide" @open-ticker="openChatTicker"
                    @new-chat="chartDecision?.clearChatAssessment(); openSide('chat')" />
  </div>
</template>

<style>
@media (max-width:950px) {
  .analysis-grid.has-viewer { grid-template-columns:minmax(0, 1fr); }
  .analysis-grid.has-viewer > .chart-panel { min-width:0; }
}
@media (min-width:951px) and (max-width:1219px) {
  .analysis-grid.has-viewer { grid-template-columns:280px minmax(0, 1fr); gap:14px; }
  main:not(.popout) .analysis-grid.has-viewer > .inspector { grid-column:1/-1; contain:none; }
}
@media (min-width:1220px) {
  main:has(.analysis-grid.has-viewer), main:has(.watchlists-workspace) { max-width:1780px; }
  .analysis-grid.has-viewer { grid-template-columns:clamp(280px, 20vw, 330px) minmax(0, 1fr) 280px; gap:14px; }
  .analysis-grid.has-viewer > .notice { grid-column:2/-1; }
}
.market-session { display:flex; align-items:center; flex-wrap:wrap; gap:12px 20px; margin-bottom:18px; font-size:14px; }
.market-state { white-space:nowrap; }
.market-state::before { content:""; display:inline-block; width:9px; height:9px; margin-right:6px; border-radius:50%; background:#738078; }
.market-state.live::before { background:#098544; }
.market-state.delayed::before { background:#bb7200; }
.market-state.stopped::before { background:#b63730; }
.chart-panel:has(.stock-search) { overflow:visible; }
.chart-panel .panel-heading { flex-wrap:wrap; align-items:center; gap:8px; }
.chart-panel .panel-heading .chart-actions { flex-flow:row wrap; gap:8px; }
.market-session small { display:block; margin-top:4px; color:#486255; }
.market-session button { margin-left:auto; }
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
.panel-popout { max-width: none; padding: 14px; }
.popout-order > :not(#manual-order) { display: none !important; }
.popout-button { min-width: 30px; height: 28px; padding: 0 8px; }
.analysis-grid.expanded { grid-template-columns: minmax(0, 1fr); }
.side-open { position: fixed; inset: 0 0 0 auto; z-index: 100; width: min(460px, 100%); box-sizing: border-box; overflow: auto; overscroll-behavior: contain; background: #f5f8f5; padding: 12px; box-shadow: -6px 0 28px #163c3226; }
.chat-launch { position: fixed; bottom: max(22px, env(safe-area-inset-bottom)); right: max(22px, env(safe-area-inset-right)); z-index: 98; width: 56px; height: 56px; padding: 0; display: grid; place-items: center; border: 1px solid #ffffff80; border-radius: 50%; background: #12564d; color: white; box-shadow: 0 5px 18px #113e3540; }
.chat-launch:hover { background: #093f39; color: white; }
.side-open.chat-window { width: min(700px, 100%); padding: 0; background: white; }
.close-side { display: block; margin: 0 0 12px auto; position: sticky; top: 0; z-index: 2; background: white; }
.side-open .decision-roles { grid-template-columns: minmax(0, 1fr); }
.side-open img { max-width: 100%; }
.side-open .chart-decision { overflow-wrap: anywhere; }
.popout > :not(.analysis-grid, .summary-grid, .chart-decision-active, .capture-render, .notice) { display: none !important; }
.popout .analysis-grid { grid-template-columns: 1fr; }
.popout-chart .summary-grid, .popout-chart .inspector { display: none !important; }
.popout-inspector .summary-grid, .popout-inspector .chart-panel { display: none !important; }
.popout-quote .analysis-grid { display: none !important; }
.popout-chart .chart-canvas { height: calc(100vh - 250px); min-height: 360px; }
.popout-chart .bull-chart .bull-canvas { height: calc(100vh - 285px); min-height: 360px; }
</style>

<style>
#app .live-danger-banner { position:sticky; top:0; z-index:95; display:flex; flex-wrap:wrap; align-items:center; justify-content:center; gap:2px 12px; margin:0; padding:4px 12px; border-bottom:1px solid var(--term-sell); background:var(--term-sell-soft); color:var(--term-text); font-size:12.5px; line-height:1.5; }
#app .live-danger-banner span { min-width:0; max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
#app .live-danger-banner a { color:inherit; font-weight:700; text-decoration:underline; white-space:nowrap; }
@media (max-width:560px) { #app .live-danger-banner span { flex:1 1 100%; text-align:center; white-space:normal; } }
</style>
