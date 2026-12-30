<script setup>
import SpyComparison from './SpyComparison.vue'
import { contractLabel } from '../contractLabel'
import { dayChange } from '../portfolioFormatting'
import { computed, ref, watch, onMounted, onBeforeUnmount } from 'vue'
import { postJson, requestJson, patchJson, responseErrorMessage } from '../api'
import { backendRevisionProblem } from '../apiRevision'
import { startTargetChanged } from '../startGuard'
import PaperAccount from './PaperAccount.vue'
import StockIcon from './StockIcon.vue'
import AutomationAdvanced from './AutomationAdvanced.vue'
import AutomationInsights from './AutomationInsights.vue'
import StandingAutomation from './StandingAutomation.vue'
import SchwabStatus from './SchwabStatus.vue'
import HorizonPicker from './HorizonPicker.vue'
import UniversePicker from './UniversePicker.vue'
import Recommendations from './Recommendations.vue'
import ExplainButton from './ExplainButton.vue'
import ShowMore from './ShowMore.vue'
import {
  DEFAULT_UNIVERSE_CATALOG, buildUniversePayload, createUniverseState, resolveUniverseState,
  universeStateFromSymbols,
} from '../universe'
import {
  AUTOMATION_INTERVALS, HIGH_RISK_INTRADAY_STRATEGY, buildRiskOverrides, buildStartPayload, clampRiskOverride,
  collectRunInsights, confirmedMap, normalizeAutomationInterval, normalizeAutomationOptions, normalizeNewsMode,
  confirmationRequest, normalizeSelection, normalizeSelectionPayload, pendingConfirmations, riskDisplayLabel, riskLevelHelp,
  STOP_RISK_CAPS, formatPercentValue, openStopRisk,
} from '../automationOptions'
import {
  DEFAULT_HORIZON,
  RECOMMENDATIONS_REFRESH_URL,
  createLatestRequestController,
  fetchRecommendations,
  getHorizon,
  horizonForInterval,
  normalizeHorizon,
  pollRecommendationJob,
  unavailableRecommendations,
} from '../horizons'
import { parseAutomationPlanParams } from '../analyzer'
import { openPopoutWindow, routeHref } from '../routes'
import PortfolioSwitcher from './PortfolioSwitcher.vue'
import AccountAutomations from './AccountAutomations.vue'
import AutomationBadge from './AutomationBadge.vue'
import SymbolChart from './SymbolChart.vue'
import { ALL_PORTFOLIOS, aggregatePositions, automationCounts, portfolioAutomation, readPositionsScope, sortPositionRows, writePositionsScope } from '../accounts.js'
import { normalizeFeasibility, pauseSummary, pausedStrategies, runEventLines, runPhase, statusLabel } from '../automationPause'
const props=defineProps({profile:Object,portfolio:Object,portfolios:Array,section:{type:String,default:''},
  // Onboarding defaults: preselect a horizon before the user chooses; show the preferred risk as a hint only.
  preferredHorizon:{type:String,default:null},preferredRiskPercent:{type:Number,default:null}})
// The position whose chart (entry, active stop, target, fills) shows under the positions list.
const chartSymbol = ref('')
watch(() => props.portfolio?.id, () => { chartSymbol.value = '' })
// A pop-out window shows one section; the full desk shows all of them with pop-out buttons.
const shows = name => !props.section || props.section === name
const POPOUT_SIZES = { setup: { width: 1180, height: 860 }, decisions: { width: 1000, height: 640 }, positions: { width: 1180, height: 820 }, blotter: { width: 1100, height: 820 } }
function popOut(panel) { openPopoutWindow(routeHref('automation', { panel }), 'automation-' + panel, POPOUT_SIZES[panel]) }
const emit=defineEmits(['select','changed','busy'])
const initialPlan = parseAutomationPlanParams(location.search)
const urlSymbol = initialPlan.symbol || new URLSearchParams(location.search).get('symbol') || ''
const planned = Boolean(initialPlan.horizon || initialPlan.interval)
const startHorizon = !planned && props.preferredHorizon ? props.preferredHorizon : null
const initialInterval = initialPlan.interval || (startHorizon ? getHorizon(startHorizon).defaultInterval : '15m')
const horizonMode = ref(planned ? 'pinned' : 'auto')
const horizon = ref(initialPlan.horizon || startHorizon || horizonForInterval(initialInterval) || DEFAULT_HORIZON)
const allowOvernight = ref(true)
const guidedHref = routeHref('guided')
const guidedPlan = computed(() => props.portfolio?.guided_plan?.status === 'active' ? props.portfolio.guided_plan : null)
const guidedOptedIn = computed(() => Boolean(guidedPlan.value))
const selectedMode = ref(planned && ['scalp', 'intraday'].includes(initialPlan.horizon) ? 'legacy' : 'active')
const activeEngine = ref(planned || urlSymbol ? 'swing_auto' : 'multi_sleeve')
const legacyEngine = ref('classic')
const multiDayOptionsSleeve = ref(false)
const mode = computed(() => selectedMode.value)
const isMultiSleeve = computed(() => mode.value === 'active' && activeEngine.value === 'multi_sleeve')
const isHighRiskLegacy = computed(() => mode.value === 'legacy' && legacyEngine.value === 'high_risk')
const highRiskTier = ref('very_high')
const highRiskInterval = ref('15m')
const highRiskStrategies = ref(['open_dip_reclaim', 'gap_and_go', 'squeeze_breakout', 'vwap_trend_pullback', 'ibs_flush_snapback'])
const highRiskAllow0dte = ref(false)
const highRiskCustomParams = ref({})
const highRiskExplicitMaxPos = ref(null)
const HR_NUMERIC_PARAM_KEYS = ['risk_pct', 'max_position_pct', 'max_positions', 'max_open_stop_risk', 'daily_loss_limit']
const optionExpiryCutoff = ref('day_before')
const smallPortfolioOptionsOverride = ref(false)
const smallPortfolioThreshold = computed(() => engineOptions.value.smallPortfolioOptionThreshold || 6000)
const isSmallPortfolio = computed(() => {
  const value = Number(props.portfolio?.value)
  return Number.isFinite(value) && value < smallPortfolioThreshold.value
})
let horizonTouched = planned
let pendingPlanRiskPct = initialPlan.riskPct
const engineOptions = ref(normalizeAutomationOptions(null)), optionsError = ref('')
const hrCatalog = computed(() => engineOptions.value.highRiskIntraday)
const activeHighRiskTier = computed(() =>
  hrCatalog.value.tiers.find(t => t.id === highRiskTier.value) || hrCatalog.value.tiers[1] || hrCatalog.value.tiers[0],
)
const hrIntervalChoices = computed(() =>
  AUTOMATION_INTERVALS.filter(item => hrCatalog.value.intervals.includes(item.value)),
)
function toggleHighRiskStrategy(id) {
  if (active.value || paused.value || busy.value || savingRisk.value) return
  if (highRiskStrategies.value.includes(id)) {
    highRiskStrategies.value = highRiskStrategies.value.filter(s => s !== id)
  } else {
    highRiskStrategies.value = [...highRiskStrategies.value, id]
  }
}
function selectAllHighRiskStrategies() {
  if (active.value || paused.value || busy.value || savingRisk.value) return
  highRiskStrategies.value = hrCatalog.value.strategies.map(s => s.id)
}
function pickHighRiskTier(tierId) {
  if (active.value || paused.value || busy.value || savingRisk.value || guidedOptedIn.value) return
  highRiskTier.value = tierId
  highRiskCustomParams.value = {}
  highRiskExplicitMaxPos.value = null
}
function resetHighRiskDraft() {
  highRiskTier.value = hrCatalog.value.defaultTier || 'very_high'
  highRiskInterval.value = hrCatalog.value.defaultInterval || '15m'
  highRiskStrategies.value = hrCatalog.value.strategies.map(s => s.id)
  highRiskAllow0dte.value = false
  highRiskCustomParams.value = {}
  highRiskExplicitMaxPos.value = null
}
function savedHighRiskSettings(universePayload, instrument, hrOverrides) {
  return {
    symbols: [...symbols.value],
    universe: universePayload,
    automation_mode: 'legacy',
    legacy_mode: true,
    strategy: HIGH_RISK_INTRADAY_STRATEGY,
    params: { ...highRiskCustomParams.value, tier: highRiskTier.value, strategies: [...highRiskStrategies.value] },
    horizon_mode: 'pinned',
    horizon: ['1m', '5m'].includes(highRiskInterval.value) ? 'scalp' : 'intraday',
    allow_overnight: false,
    option_expiry_cutoff: optionExpiryCutoff.value,
    small_portfolio_options_override: Boolean(instrument && isSmallPortfolio.value && smallPortfolioOptionsOverride.value),
    interval: highRiskInterval.value,
    options: !!instrument,
    mixed: instrument === 'both',
    allow_0dte: Boolean(instrument && highRiskAllow0dte.value),
    news_mode: newsMode.value,
    ignore_news: newsMode.value === 'off',
    ai_review: false,
    supervisor: false,
    risk_overrides: { ...hrOverrides },
  }
}
const universeCatalog = computed(() => engineOptions.value.universe || DEFAULT_UNIVERSE_CATALOG)
const universeState = ref(
  urlSymbol
    ? createUniverseState({ preset: 'custom', included: [urlSymbol], focus: { [urlSymbol.toUpperCase()]: 'high' } })
    : createUniverseState({ preset: 'curated' }),
)
const holdings = computed(() => {
  const grouped = new Map()
  for (const p of props.portfolio.positions) {
    const option = p.instrument === 'OPTION'
    const symbol = option ? p.symbol.replace(/\s*\d{6}[CP]\d{8}$/, '') : p.symbol
    if (!grouped.has(symbol)) grouped.set(symbol, [])
    grouped.get(symbol).push(option ? p.shares + ' × ' + contractLabel(p.symbol) : p.shares + ' shares')
  }
  return grouped
})
const heldSymbols = computed(() => [...holdings.value.keys()])
const resolvedUniverse = computed(() => resolveUniverseState(universeState.value, universeCatalog.value, heldSymbols.value))
const symbols = computed(() => resolvedUniverse.value.symbols)
const invalid = computed(() => [])
const recommendations = ref(unavailableRecommendations(DEFAULT_HORIZON))
const recommendationsLoading = ref(false)
const recommendationsRefreshing = ref(false)
const recommendationsRefreshError = ref('')
const recommendationsRefreshProgress = ref(null)
const validSymbols = computed(() => symbols.value)
const validSymbolsKey = computed(() => validSymbols.value.join(','))
const focusKey = computed(() => JSON.stringify(resolvedUniverse.value.focusMap))
const primarySymbol = computed(() => symbols.value[0] || '')
const activeHorizonOptions = [getHorizon('swing')]
const activeIntervalChoices = [{ value: '1d', label: '1 day' }]
const intervalChoices = computed(() => {
  const base = AUTOMATION_INTERVALS.filter(item => engineOptions.value.intervals.includes(item.value))
  if (horizon.value === 'swing' || interval.value === '1d' || engineOptions.value.intervals.includes('1d')) {
    return [...base, { value: '1d', label: '1 day' }]
  }
  return base
})
const interval = ref(initialInterval), lists = ref([]), state = ref(null)
// News is decided automatically by the backend (auto). "off" is an override inside Advanced settings only.
const newsMode = ref('auto'), supervisor = ref(false), riskValues = ref({})
// Prompt 78 E: strategies are selected per ticker by the backend. AI trade review (default on) puts the AI
// analyst/reviewer over any active strategy's Python signal; Python still sizes, gates and exits every order.
const aiReview = ref(true)
let newsModeTouched = false
function setNewsMode(value) { newsMode.value = normalizeNewsMode(value); newsModeTouched = true }
const restoreNote = ref('')
// Selection preview before a run (deterministic; "Check with AI" is an explicit paid button) and live state after.
const preview = ref(normalizeSelectionPayload(null)), previewLoading = ref(false), previewError = ref(''), previewAi = ref(false)
const checking = ref(false), confirmProposals = ref(false)
const liveSelections = computed(() => (state.value?.symbols ?? []).map(item => {
  const norm = normalizeSelection(item.selection, item.symbol)
  if (!norm) return null
  return { ...norm, focus: item.focus || norm.focus, category: item.category || norm.category, inPosition: Boolean(item.in_position || norm.inPosition) }
}).filter(Boolean))
const runIsAuto = computed(() => state.value?.run?.selection === 'auto')
const effectiveHorizonLabel = computed(() => {
  if (active.value && state.value?.run?.horizon_mode === 'auto') return 'auto'
  if (active.value && state.value?.run?.horizon) return state.value.run.horizon
  return horizonMode.value === 'auto' ? 'auto' : horizon.value
})
const selections = computed(() => active.value && runIsAuto.value ? liveSelections.value : preview.value.items)
const pending = computed(() => active.value ? [] : pendingConfirmations(preview.value.items))
const pendingSymbols = computed(() => pending.value.map(p => p.symbol).join(', '))
// Prompt 87 (G17): a preview counts as ready only for the exact book and settings it was computed for.
const previewContext = computed(() => JSON.stringify([props.portfolio.id, selectedMode.value, activeEngine.value, legacyEngine.value,
  highRiskTier.value, highRiskInterval.value, highRiskStrategies.value.join(','), highRiskAllow0dte.value,
  horizonMode.value, horizon.value, interval.value, allowOvernight.value, validSymbolsKey.value, focusKey.value]))
const previewFor = ref('')
const previewReady = computed(() => !previewLoading.value && previewFor.value === previewContext.value
  && preview.value.items.length === validSymbols.value.length)
const attaching = ref(true), attachedBook = ref('')
const runAttached = computed(() => !attaching.value && attachedBook.value === props.portfolio.id)
const startReady = computed(() => runAttached.value && !portfolioAutomation(props.portfolio)
  && (isMultiSleeve.value || (isHighRiskLegacy.value && highRiskStrategies.value.length > 0) || previewReady.value))
let previewTimer, previewSeq = 0
async function loadPreview(useAi = false) {
  clearTimeout(previewTimer)
  const seq = ++previewSeq
  const context = previewContext.value
  if (!validSymbols.value.length || active.value || isMultiSleeve.value || isHighRiskLegacy.value) {
    if (!active.value) { preview.value = normalizeSelectionPayload(null); previewFor.value = context }
    return
  }
  previewLoading.value = true
  if (useAi) checking.value = true
  previewError.value = ''
  try {
    const pinnedActive = mode.value === 'active' && horizonMode.value === 'pinned'
    const body = {
      book: props.portfolio.id,
      symbols: validSymbols.value.slice(0, universeCatalog.value.max_symbols),
      horizon: horizonMode.value === 'auto' ? 'auto' : (pinnedActive ? 'swing' : horizon.value),
      horizon_mode: horizonMode.value,
      automation_mode: mode.value,
      allow_overnight: mode.value === 'active' ? true : allowOvernight.value,
      focus: resolvedUniverse.value.focusMap,
      interval: pinnedActive ? '1d' : (interval.value === '1d' ? '1d' : normalizeAutomationInterval(interval.value)),
      ai: useAi === true,
    }
    const data = await postJson('/api/automation/selection/preview', body)
    if (seq !== previewSeq) return
    const normalized = normalizeSelectionPayload(data)
    normalized.items = normalized.items.map(item => ({
      ...item,
      focus: resolvedUniverse.value.focusMap[item.symbol] || item.focus,
      inPosition: resolvedUniverse.value.heldSet.has(item.symbol),
    }))
    preview.value = normalized
    previewFor.value = context
    previewAi.value = useAi === true
    confirmProposals.value = false
  } catch (e) { if (seq === previewSeq) previewError.value = 'Strategy preview unavailable. ' + e.message }
  finally { if (seq === previewSeq) { previewLoading.value = false; checking.value = false } }
}
function schedulePreview(){ clearTimeout(previewTimer); previewTimer=setTimeout(()=>loadPreview(false),350) }
async function recheck(){
  if(!state.value?.run?.id||checking.value)return
  checking.value=true
  try { await postJson(base+state.value.run.id+'/selection/recheck',{}) }
  catch(e){ error.value=e.message }
  finally { setTimeout(()=>{checking.value=false},4000) }
}
const confirming = ref(false)
// Per-ticker confirmation feedback, kept apart from poll status so a later poll error cannot erase it.
const confirmFeedback = ref({ run: '', result: '', problems: '' })
// Owner confirmations (one ticker, or "Confirm all"). Each request carries the server's key for the exact proposal the
// owner reviewed and goes through the per-ticker check (run running and unpaused, evidence unchanged, the same
// proposal), one at a time, so a proposal that changed meanwhile is refused and reported, never guessed. Feedback stays
// on the run it was for.
const refusedByServer = cause => Number.isInteger(cause?.status) && cause.status >= 400 && cause.status < 500
// A lost response settles only when the refreshed run shows that ticker owner-confirmed with a receipt naming the very
// proposal key sent; a confirmation of another proposal (even with the same settings) leaves the outcome unknown.
const confirmedAs = item => Boolean(item.proposalKey) && liveSelections.value.some(s => s.symbol === item.symbol
  && s.source === 'owner' && s.status === 'active' && s.active.some(member => member.receiptKey === item.proposalKey))
async function confirmSelections(items){
  const runId=state.value?.run?.id
  if(!runId||confirming.value||!items?.length)return
  confirming.value=true
  confirmFeedback.value={ run: runId, result: '', problems: '' }
  const refused=[], unknown=[]
  let confirmed=0, refreshed=false
  try {
    for(const item of items){
      if(!current(runId)) break // the owner moved to another run or portfolio: confirm nothing more
      try { await postJson(base+runId+'/selection/confirm',confirmationRequest(item)); confirmed+=1 }
      catch(e){ (refusedByServer(e)?refused:unknown).push({ item, message: e.message }) }
    }
    if(current(runId)){
      observation++ // a poll that started before these confirmations must not paint the old proposals back
      refreshed=await refresh(runId)===true
    }
  } finally {
    confirming.value=false
  }
  if(!current(runId)) return
  const settled=refreshed?unknown.filter(entry=>confirmedAs(entry.item)):[]
  const open=unknown.filter(entry=>!settled.includes(entry))
  confirmed+=settled.length
  const listed=entries=>entries.map(entry=>`${entry.item.symbol}: ${entry.message}`).join(' · ')
  const problems=[]
  if(refused.length) problems.push(`Not confirmed: ${listed(refused)} Re-check, then confirm again.`)
  if(open.length) problems.push(`Outcome unknown: ${listed(open)} Check the list before confirming again.`)
  confirmFeedback.value={ run: runId,
    result: `Confirmed ${confirmed} of ${items.length} proposed strateg${items.length===1?'y':'ies'}.`,
    problems: problems.join(' ') }
}
const shownConfirmFeedback = computed(() => confirmFeedback.value.run && confirmFeedback.value.run === state.value?.run?.id
  ? confirmFeedback.value : null)
const confirmSelection = item => confirmSelections([item])
const recReadTracker = createLatestRequestController(flag => { recommendationsLoading.value = flag })
const recRefreshTracker = createLatestRequestController(flag => { recommendationsRefreshing.value = flag })
async function loadRecommendations() {
  const controller = recReadTracker.begin()
  const primarySel = preview.value.items.find(s => s.symbol === primarySymbol.value)
  const targetHorizon = horizonMode.value === 'auto'
    ? (primarySel?.horizon || (allowOvernight.value ? 'swing' : 'intraday'))
    : horizon.value
  try {
    const payload = await fetchRecommendations({ horizon: targetHorizon, symbol: primarySymbol.value },
      globalThis.fetch, { signal: controller.signal })
    if (recReadTracker.isCurrent(controller)) recommendations.value = payload
  } catch (e) {
    if (e?.name !== 'AbortError' && recReadTracker.isCurrent(controller)) {
      recommendations.value = unavailableRecommendations(targetHorizon)
    }
  } finally {
    recReadTracker.finish(controller)
  }
}
function onGateSaved() {
  loadRecommendations()
  schedulePreview()
}
// Re-runs the walk-forward sweep (cached history by default, or Schwab fetch when explicitly requested by the owner).
async function refreshRecommendations(targets, { fetchHistory = false } = {}) {
  if (recommendationsRefreshing.value) return
  const controller = recRefreshTracker.begin()
  recommendationsRefreshError.value = ''
  recommendationsRefreshProgress.value = null
  const list = Array.isArray(targets) && targets.length ? targets : [primarySymbol.value].filter(Boolean)
  const body = horizonMode.value === 'auto'
    ? { horizons: allowOvernight.value ? ['swing', 'intraday', 'scalp'] : ['intraday', 'scalp'], symbols: list.slice(0, universeCatalog.value.max_symbols), fetch: fetchHistory === true }
    : { horizon: horizon.value, symbols: list.slice(0, universeCatalog.value.max_symbols), fetch: fetchHistory === true }
  try {
    const response = await globalThis.fetch(RECOMMENDATIONS_REFRESH_URL, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, cache: 'no-store', signal: controller.signal,
      body: JSON.stringify(body),
    })
    let data = null
    try { data = await response.json() } catch { data = null }
    if (!recRefreshTracker.isCurrent(controller)) return
    if (!response.ok || !data?.job_id) {
      recommendationsRefreshError.value = responseErrorMessage(data, response.status)
      return
    }
    if (data?.progress) recommendationsRefreshProgress.value = data.progress
    await pollRecommendationJob(data.job_id, globalThis.fetch, {
      signal: controller.signal,
      onProgress: job => {
        if (recRefreshTracker.isCurrent(controller) && job?.progress) {
          recommendationsRefreshProgress.value = job.progress
        }
      },
    })
    if (recRefreshTracker.isCurrent(controller)) {
      await loadEngineOptions()
      await loadRecommendations()
      if (!active.value) await loadPreview(false)
    }
  } catch (e) {
    if (e?.name !== 'AbortError' && recRefreshTracker.isCurrent(controller)) {
      recommendationsRefreshError.value = e.message || 'Could not refresh recommendations.'
    }
  } finally {
    if (recRefreshTracker.isCurrent(controller)) recommendationsRefreshProgress.value = null
    recRefreshTracker.finish(controller)
  }
}
function pickHorizon(nextHorizon) {
  horizonTouched = true
  horizonMode.value = 'pinned'
  onHorizonChange(nextHorizon)
}
function setHorizonMode(mode) {
  horizonTouched = true
  horizonMode.value = mode === 'pinned' ? 'pinned' : 'auto'
}
// Preferences load after the desk; apply the account's default horizon once if the user explicitly pinned.
watch(() => props.preferredHorizon, value => {
  if (value && !horizonTouched && horizonMode.value === 'pinned' && !active.value && !busy.value) onHorizonChange(value)
})
function onHorizonChange(nextHorizon) {
  const normalized = normalizeHorizon(nextHorizon)
  if (normalized === horizon.value) return
  horizon.value = normalized
  interval.value = getHorizon(normalized).defaultInterval
}
// In pinned single-horizon mode, horizon and candle interval must agree.
watch(interval, value => {
  if (horizonMode.value !== 'pinned') return
  const matching = horizonForInterval(value)
  if (matching && matching !== horizon.value) horizon.value = matching
})
watch([horizonMode, horizon, allowOvernight, validSymbolsKey], () => {
  loadRecommendations()
}, { immediate: true })
// The selection preview follows tickers, mode, engine, horizon mode, overnight toggle and focus weights (deterministic, no model call).
watch([() => props.portfolio.id, selectedMode, activeEngine, legacyEngine, horizonMode, horizon, interval, allowOvernight, validSymbolsKey, focusKey], schedulePreview, { immediate: true })
const riskCheck=computed(()=>buildRiskOverrides(riskValues.value,engineOptions.value.riskDefaults))
const riskInvalid=computed(()=>Object.keys(riskCheck.value.errors).length>0)
function resolvedHighRiskMaxPosOverride() {
  const rawOverrides = riskCheck.value.overrides
  if ('max_position_pct' in rawOverrides) return rawOverrides.max_position_pct
  if (highRiskExplicitMaxPos.value !== null && 'max_position_pct' in riskValues.value) {
    const cur = Number(riskValues.value.max_position_pct)
    if (Number.isFinite(cur) && Math.abs(cur - highRiskExplicitMaxPos.value) <= 1e-12) {
      return highRiskExplicitMaxPos.value
    }
  }
  return null
}
const effectiveHighRiskMetrics = computed(() => {
  const tier = activeHighRiskTier.value
  if (!tier) return null
  const custom = highRiskCustomParams.value || {}
  const riskPct = typeof custom.risk_pct === 'number' ? custom.risk_pct : tier.risk_pct
  const maxConf = Math.min(0.10, Math.max(tier.max_confluence_risk_pct, riskPct * (tier.confluence_boost || 1.25)))
  let maxPos = typeof custom.max_position_pct === 'number' ? custom.max_position_pct : tier.max_position_pct
  const rawAdvMaxPos = resolvedHighRiskMaxPosOverride()
  if (rawAdvMaxPos !== null) {
    const clampedAdv = clampRiskOverride('max_position_pct', rawAdvMaxPos, engineOptions.value.riskOverrideBounds)
    if (clampedAdv !== null) maxPos = Math.min(maxPos, clampedAdv)
  }
  return {
    ...tier,
    risk_pct: riskPct,
    max_confluence_risk_pct: maxConf,
    max_position_pct: maxPos,
    max_positions: typeof custom.max_positions === 'number' ? custom.max_positions : tier.max_positions,
    max_open_stop_risk: typeof custom.max_open_stop_risk === 'number' ? custom.max_open_stop_risk : tier.max_open_stop_risk,
    daily_loss_limit: typeof custom.daily_loss_limit === 'number' ? custom.daily_loss_limit : tier.daily_loss_limit,
  }
})
async function loadEngineOptions(){
  try {
    const next=normalizeAutomationOptions(await requestJson('/api/automation/options'))
    engineOptions.value=next
    optionsError.value=''
    if(!newsModeTouched)newsMode.value=next.newsModeDefault
    const nextRisk = { ...next.riskDefaults, ...riskCheck.value.overrides }
    if (pendingPlanRiskPct !== null && 'risk_pct' in next.riskDefaults) {
      nextRisk.risk_pct = pendingPlanRiskPct
      pendingPlanRiskPct = null
    }
    riskValues.value = nextRisk
  } catch(e) { optionsError.value='Engine options unavailable. Combined strategies and advanced thresholds are hidden. '+e.message }
}
const error=ref(''), busy=ref(false)
watch(busy, value => emit('busy', value))   // AC-1: the app keeps the portfolio fixed while the desk works
const active=computed(()=>!!state.value?.run.enabled)
const phase=computed(()=>runPhase(state.value?.run))
const paused=computed(()=>phase.value==='paused')
const deskStatus=computed(()=>{
  if (guidedOptedIn.value) return 'Guided Investing · automation disabled'
  const status = state.value?.run?.state || portfolioAutomation(props.portfolio)?.state
  return ({ running: 'Running', paused: 'Paused', waiting_open: 'Waiting for the open', stopped: 'Stopped' })[status]
    || statusLabel({ phase:phase.value, popout:!!props.section })
})
const pauseInfo=computed(()=>paused.value ? pauseSummary(state.value.run) : null)
const pauseStrategies=computed(()=>pausedStrategies(state.value))
const history=computed(()=>runEventLines(state.value?.events))
const lossEvent = computed(() => state.value?.events?.find(event => event.kind === 'daily_loss'))
const feasibility=ref(null), checkingPause=ref(false), pauseError=ref('')
const options=ref(false), previous=ref(null)
watch(active, value => { if (!value) schedulePreview() })
function restore() {
  const saved = previous.value
  if (saved.universe && typeof saved.universe === 'object') {
    universeState.value = createUniverseState(saved.universe, universeCatalog.value)
  } else if (Array.isArray(saved.symbols) && saved.symbols.length) {
    universeState.value = universeStateFromSymbols(saved.symbols, universeCatalog.value)
  }
  if (saved.horizon === 'multi_sleeve') {
    selectedMode.value = 'active'
    activeEngine.value = 'multi_sleeve'
    legacyEngine.value = 'classic'
    multiDayOptionsSleeve.value = saved.multi_day_options_sleeve === true
    horizonMode.value = 'pinned'
    horizon.value = 'swing'
    interval.value = '1d'
    allowOvernight.value = true
  } else if (saved.strategy === HIGH_RISK_INTRADAY_STRATEGY) {
    selectedMode.value = 'legacy'
    legacyEngine.value = 'high_risk'
    multiDayOptionsSleeve.value = false
    allowOvernight.value = false
    const p = saved.params && typeof saved.params === 'object' ? saved.params : {}
    if (hrCatalog.value.tiers.some(t => t.id === p.tier)) highRiskTier.value = p.tier
    if (Array.isArray(p.strategies) && p.strategies.length) highRiskStrategies.value = [...p.strategies]
    const custom = {}
    for (const key of HR_NUMERIC_PARAM_KEYS) {
      if (typeof p[key] === 'number' && Number.isFinite(p[key])) custom[key] = p[key]
    }
    highRiskCustomParams.value = custom
    const restoredExplicitMaxPos = Number(saved.risk_overrides?.max_position_pct)
    highRiskExplicitMaxPos.value = Number.isFinite(restoredExplicitMaxPos) ? restoredExplicitMaxPos : null
    highRiskInterval.value = normalizeAutomationInterval(saved.interval || hrCatalog.value.defaultInterval)
    highRiskAllow0dte.value = Boolean(saved.risk_overrides?.allow_0dte || saved.allow_0dte)
  } else {
    highRiskCustomParams.value = {}
    highRiskExplicitMaxPos.value = null
    multiDayOptionsSleeve.value = false
    if (saved.automation_mode === 'legacy' || saved.legacy_mode) {
      selectedMode.value = 'legacy'
      legacyEngine.value = 'classic'
    } else {
      selectedMode.value = 'active'
      activeEngine.value = 'swing_auto'
    }
    if (saved.horizon_mode === 'auto') {
      horizonMode.value = 'auto'
    } else if (saved.horizon) {
      horizonMode.value = 'pinned'
      horizon.value = normalizeHorizon(saved.horizon)
    }
  }
  if (typeof saved.allow_overnight === 'boolean' && saved.horizon !== 'multi_sleeve' && saved.strategy !== HIGH_RISK_INTRADAY_STRATEGY) allowOvernight.value = saved.allow_overnight
  if (saved.option_expiry_cutoff === 'day_before') {
    optionExpiryCutoff.value = 'day_before'
  }
  smallPortfolioOptionsOverride.value = saved.small_portfolio_options_override === true
  if (saved.interval && saved.strategy !== HIGH_RISK_INTRADAY_STRATEGY) {
    interval.value = saved.interval === '1d' ? '1d' : normalizeAutomationInterval(saved.interval)
    if (!saved.horizon && saved.horizon_mode !== 'auto') {
      const matched = horizonForInterval(interval.value)
      if (matched) horizon.value = matched
    }
  }
  // Earlier runs stored a fixed strategy; it is not restored because strategies are now selected per ticker.
  aiReview.value = saved.strategy === HIGH_RISK_INTRADAY_STRATEGY
    ? false
    : (typeof saved.ai_review === 'boolean' ? saved.ai_review : saved.mode === 'openai')
  options.value = (saved.strategy === HIGH_RISK_INTRADAY_STRATEGY || aiReview.value)
    ? (saved.mixed ? 'both' : !!saved.options)
    : false
  if (saved.news_mode || typeof saved.ignore_news === 'boolean') { newsMode.value = normalizeNewsMode(saved.news_mode, saved.ignore_news); newsModeTouched = true }
  if (typeof saved.supervisor === 'boolean') supervisor.value = saved.supervisor && aiReview.value
  if (saved.risk_overrides && typeof saved.risk_overrides === 'object') {
    const restoredRisk = { ...engineOptions.value.riskDefaults, ...saved.risk_overrides }
    if (saved.strategy === HIGH_RISK_INTRADAY_STRATEGY && 'allow_0dte' in engineOptions.value.riskDefaults) {
      restoredRisk.allow_0dte = engineOptions.value.riskDefaults.allow_0dte
    }
    riskValues.value = restoredRisk
  }
  const old = saved.selection === 'auto' || saved.strategy === HIGH_RISK_INTRADAY_STRATEGY || saved.horizon === 'multi_sleeve'
    ? ''
    : (saved.strategy && saved.strategy !== 'ai' ? saved.strategy : saved.mode === 'openai' ? 'earlier AI-reviewed SMA' : saved.mode)
  restoreNote.value = old ? `Earlier settings (${old}) were restored into Auto strategy selection for these tickers, horizon and risk rules.` : ''
  confirmProposals.value = false
}
watch(() => props.portfolio.id, () => { options.value = false; smallPortfolioOptionsOverride.value = false; highRiskAllow0dte.value = false }, { immediate: true })
const savingRisk=ref(false)
const riskHelp=computed(()=>riskLevelHelp(props.portfolio.risk_level,{options:aiReview.value&&options.value===true,riskPctByLevel:engineOptions.value.riskPctByLevel}))
// Options, the scanner and the supervisor all need AI trade review in Classic Legacy mode.
watch(aiReview,value=>{ if(!value){ if(!isHighRiskLegacy.value) options.value=false; supervisor.value=false } })
async function setRisk(event) {
  const level=event.target.value
  event.target.value=props.portfolio.risk_level
  savingRisk.value=true
  error.value=''
  try {
    await patchJson(`/api/profiles/${props.profile.id}/portfolios/${props.portfolio.id}/risk`,{level})
    emit('changed')
  } catch(e) { error.value=e.message }
  finally { savingRisk.value=false }
}
// The backend entry engine claims and analyzes each completed candle. This page only starts, stops and polls.
const base='/api/paper/automation/'
let timer, disposed=false, observation=0, checkSequence=0, attachSequence=0, attachController
function current(id) { return !disposed && state.value?.run.id===id }
function stopPolling() { clearInterval(timer); timer=undefined }
async function refresh(id) {
  if (busy.value) return false
  const before=observation
  try {
    const next=await requestJson(base+id)
    if (!current(id) || busy.value || before!==observation) return false
    const wasRunning=active.value
    state.value=next
    if (!next.run.enabled) { stopPolling(); if(wasRunning) emit('changed') }
    return true
  } catch(e) {
    if(current(id) && before===observation) error.value=e.message // an older poll's failure is as stale as its result
    return false
  }
}
function observe(next) {
  observation++
  attachSequence++
  attachController?.abort()
  stopPolling()
  state.value=next
  if (next?.run?.book === props.portfolio.id) {
    attachedBook.value = props.portfolio.id
    attaching.value = false
  }
  if (next?.run.enabled) {
    const id=next.run.id
    timer=setInterval(()=>refresh(id),2500)
  }
}
async function attach(book) {
  attachController?.abort()
  const controller = attachController = new AbortController()
  const seq = ++attachSequence
  attaching.value = true
  attachedBook.value = ''
  if (state.value && state.value.run.book!==book) { stopPolling(); state.value=null }
  previous.value=null
  const encoded=encodeURIComponent(book)
  const [run, settings]=await Promise.allSettled([
    requestJson(base+'active/'+encoded, { signal: controller.signal }),
    requestJson(base+'settings/'+encoded, { signal: controller.signal }),
  ])
  if(disposed || seq !== attachSequence || controller.signal.aborted || book!==props.portfolio.id)return
  if(settings.status==='fulfilled')previous.value=settings.value
  if(run.status==='fulfilled'){
    attachedBook.value = book
    if(run.value && (!active.value || run.value.run.id !== state.value?.run?.id)){
      observe(run.value)
      if(previous.value)restore()
    }
  }
  if(run.status==='rejected' || settings.status==='rejected'){
    error.value=(run.reason ?? settings.reason).message
  }
  attaching.value = false
}
watch(()=>props.portfolio.id,attach,{immediate:true})
watch([() => props.portfolio?.automation?.run_id, busy], ([runId, isBusy]) => {
  if (runId && runId !== state.value?.run?.id && !isBusy) attach(props.portfolio.id)
})
const pausedKey=computed(()=>paused.value ? state.value.run.id+'|'+state.value.run.paused_at : null)
watch(pausedKey, key=>{
  checkSequence++
  feasibility.value=null
  checkingPause.value=false
  pauseError.value=''
  if(key && (shows('setup') || props.section==='decisions')) checkPause()
})
async function checkPause() {
  if(!paused.value)return
  const id=state.value.run.id
  const sequence=++checkSequence
  feasibility.value=null
  checkingPause.value=true
  pauseError.value=''
  try {
    const response=await requestJson(base+id+'/feasibility')
    if(current(id)&&sequence===checkSequence)feasibility.value=normalizeFeasibility(response)
  } catch(e) {
    if(current(id)&&sequence===checkSequence)pauseError.value=e.message
  } finally {
    if(sequence===checkSequence)checkingPause.value=false
  }
}
async function runAction(action, body={}) {
  const id=state.value?.run.id
  if(!id || busy.value)return
  busy.value=true
  observation++
  error.value=''
  pauseError.value=''
  try {
    const next=await postJson(base+id+'/'+action,body)
    if(current(id))observe(next)
    emit('changed')
  } catch(e) {
    if(!current(id))return
    if(action==='resume'){
      await checkPause()
      pauseError.value=e.message
    } else {
      error.value=e.message
    }
  } finally {
    busy.value=false
  }
}
function startFresh() {
  const destination=props.portfolio.webull?'Webull paper':'local paper'
  if(window.confirm('Replace the paused run using its settings for '+props.portfolio.name+' ('+destination+')?')){
    runAction('start-fresh',{webull_paper:!!props.portfolio.webull})
  }
}
async function start() {
  busy.value = true
  error.value = ''
  // AC-1: everything Start submits is fixed now, before any await. If the portfolio, profile or preview inputs
  // change while the revision check runs (header switch, another tab), nothing is posted.
  const startBook = props.portfolio.id
  const startContext = previewContext.value
  try {
    const riskOverrides = riskCheck.value.overrides
    const isAutoHorizon = horizonMode.value === 'auto'
    const pinnedActive = !isMultiSleeve.value && mode.value === 'active' && !isAutoHorizon
    const runHorizon = isAutoHorizon ? undefined : (pinnedActive ? 'swing' : horizon.value)
    const runInterval = isMultiSleeve.value || pinnedActive
      ? '1d'
      : (isAutoHorizon ? '15m' : (interval.value === '1d' ? '1d' : normalizeAutomationInterval(interval.value)))
    const instrument = isHighRiskLegacy.value
      ? options.value
      : (mode.value === 'legacy' && aiReview.value ? options.value : false)
    const hrOverrides = isHighRiskLegacy.value
      ? (() => {
        const next = { ...riskOverrides }
        const effMaxPos = resolvedHighRiskMaxPosOverride()
        if (effMaxPos !== null) next.max_position_pct = effMaxPos
        if (instrument && highRiskAllow0dte.value) next.allow_0dte = 1
        else delete next.allow_0dte
        return next
      })()
      : riskOverrides
    const confirmed = confirmProposals.value ? confirmedMap(pending.value) : {}
    const universePayload = buildUniversePayload(universeState.value, universeCatalog.value, heldSymbols.value)
    const payload = isMultiSleeve.value
      ? buildStartPayload({
        symbol: symbols.value[0],
        symbols: symbols.value,
        webull_paper: !!props.portfolio.webull,
        interval: '1d',
        book: props.portfolio.id,
      }, {
        horizon: 'multi_sleeve',
        newsMode: newsMode.value,
        riskOverrides,
        universe: universePayload,
        multiDayOptionsSleeve: !props.portfolio.webull && multiDayOptionsSleeve.value,
        requireEmpty: true,
      })
      : isHighRiskLegacy.value
        ? buildStartPayload({
          symbol: symbols.value[0],
          symbols: symbols.value,
          webull_paper: !!props.portfolio.webull,
          options: !!instrument,
          mixed: instrument === 'both',
          interval: highRiskInterval.value,
          book: props.portfolio.id,
        }, {
          highRiskIntraday: {
            ...highRiskCustomParams.value,
            tier: highRiskTier.value,
            strategies: [...highRiskStrategies.value],
            interval: highRiskInterval.value,
          },
          newsMode: newsMode.value,
          riskOverrides: hrOverrides,
          optionExpiryCutoff: optionExpiryCutoff.value,
          smallPortfolioOptionsOverride: Boolean(instrument && isSmallPortfolio.value && smallPortfolioOptionsOverride.value),
          universe: universePayload,
          requireEmpty: true,
        })
        : buildStartPayload({
          symbol: symbols.value[0],
          symbols: symbols.value,
          webull_paper: !!props.portfolio.webull,
          options: !!instrument,
          mixed: instrument === 'both',
          interval: runInterval,
          book: props.portfolio.id,
        }, {
          selection: 'auto',
          aiReview: aiReview.value,
          confirmed,
          newsMode: newsMode.value,
          supervisor: supervisor.value,
          interval: runInterval,
          riskOverrides,
          horizon: runHorizon,
          horizonMode: horizonMode.value,
          allowOvernight: mode.value === 'active' ? true : allowOvernight.value,
          optionExpiryCutoff: optionExpiryCutoff.value,
          smallPortfolioOptionsOverride: Boolean(instrument && isSmallPortfolio.value && smallPortfolioOptionsOverride.value),
          universe: universePayload,
          legacyMode: mode.value === 'legacy' ? true : false,
          requireEmpty: true,
        })
    const mismatch = await backendRevisionProblem()
    if (mismatch) { error.value = mismatch; return }
    if (startTargetChanged({ book: startBook, context: startContext },
        { disposed, book: props.portfolio.id, context: previewContext.value, ready: startReady.value })) {
      if (!disposed) error.value = 'The portfolio or its settings changed while starting. Review the strategy preview and press Start again.'
      return
    }
    const result = await postJson(base + 'start', payload)
    if (disposed || props.portfolio.id !== startBook) { emit('changed'); return }   // started for the book it named
    previous.value = isMultiSleeve.value
      ? {
        symbols: [...symbols.value],
        universe: universePayload,
        automation_mode: 'active',
        horizon: 'multi_sleeve',
        horizon_mode: 'pinned',
        allow_overnight: true,
        interval: '1d',
        news_mode: newsMode.value,
        ignore_news: newsMode.value === 'off',
        multi_day_options_sleeve: !props.portfolio.webull && multiDayOptionsSleeve.value,
        risk_overrides: { ...riskOverrides },
      }
      : isHighRiskLegacy.value
        ? savedHighRiskSettings(universePayload, instrument, hrOverrides)
        : {
          symbols: [...symbols.value],
          universe: universePayload,
          automation_mode: mode.value,
          legacy_mode: mode.value === 'legacy',
          selection: 'auto',
          ai_review: aiReview.value,
          horizon_mode: horizonMode.value,
          horizon: isAutoHorizon ? null : runHorizon,
          allow_overnight: mode.value === 'active' ? true : allowOvernight.value,
          option_expiry_cutoff: optionExpiryCutoff.value,
          small_portfolio_options_override: Boolean(instrument && isSmallPortfolio.value && smallPortfolioOptionsOverride.value),
          interval: runInterval,
          options: !!instrument,
          mixed: instrument === 'both',
          news_mode: newsMode.value,
          ignore_news: newsMode.value === 'off',
          supervisor: supervisor.value && aiReview.value,
          risk_overrides: { ...riskOverrides },
        }
    restoreNote.value = ''
    if (disposed) return
    observe(result)
    emit('changed')
  } catch (e) { error.value = e.message } finally { busy.value = false }
}
// Mode switcher: Active (24h+) and Legacy. Guided Investing lives on its own top-level page and disables automation when opted in.
const runMode = computed(() => {
  const run = active.value || paused.value ? state.value?.run : null
  if (!run) return null
  return run.legacy_mode || run.automation_mode === 'legacy' ? 'legacy' : run.automation_mode === 'active' ? 'active' : null
})
const tradeMode = computed(() => runMode.value ?? selectedMode.value)
const modeConflict = computed(() => Boolean(runMode.value && selectedMode.value !== runMode.value))
const MODES = [['active', 'Active (24h+)'], ['legacy', 'Legacy']]
const modeLocked = () => busy.value || savingRisk.value
function normalizeActiveState() {
  options.value = false
  smallPortfolioOptionsOverride.value = false
  allowOvernight.value = true
  if (horizonMode.value === 'pinned' && (horizon.value !== 'swing' || interval.value !== '1d')) {
    horizon.value = 'swing'
    interval.value = '1d'
  }
}
function setMode(id) {
  selectedMode.value = id
  if (active.value || paused.value) return
  if (id === 'active') {
    normalizeActiveState()
  } else {
    multiDayOptionsSleeve.value = false
  }
}
watch([mode, active, paused], ([currentMode, isActive, isPaused]) => {
  if (currentMode === 'active' && !isActive && !isPaused) normalizeActiveState()
})
function setActiveEngine(engine) {
  if (active.value || paused.value || busy.value || savingRisk.value) return
  activeEngine.value = engine
  if (engine === 'multi_sleeve') {
    allowOvernight.value = true
    options.value = false
    smallPortfolioOptionsOverride.value = false
  }
}
function setLegacyEngine(engine) {
  if (active.value || paused.value || busy.value || savingRisk.value) return
  legacyEngine.value = engine
  if (engine === 'classic' && !aiReview.value) {
    options.value = false
    smallPortfolioOptionsOverride.value = false
  }
}
const runIsHighRisk = computed(() => (active.value || paused.value) && state.value?.run?.book === props.portfolio.id && state.value?.run?.strategy === HIGH_RISK_INTRADAY_STRATEGY)
watch([() => props.portfolio.id, runMode, () => state.value?.run?.id, () => state.value?.run?.strategy, () => state.value?.run?.book],
  ([bookId, running, runId, runStrategy, runBook], [prevBook, prevRunning]) => {
    const sameBook = runBook === bookId
    if (bookId !== prevBook) {
      selectedMode.value = running || (planned && ['scalp', 'intraday'].includes(initialPlan.horizon) ? 'legacy' : 'active')
      legacyEngine.value = 'classic'
      multiDayOptionsSleeve.value = false
      resetHighRiskDraft()
      riskValues.value = { ...engineOptions.value.riskDefaults }
      restoreNote.value = ''
      error.value = ''
    } else if (running && running !== prevRunning) {
      selectedMode.value = running
    }
    if (sameBook && runId && (active.value || paused.value)) {
      const savedOverrides = state.value?.run?.risk_overrides
      if (savedOverrides && typeof savedOverrides === 'object') {
        const hydratedRisk = { ...engineOptions.value.riskDefaults, ...savedOverrides }
        if (runStrategy === HIGH_RISK_INTRADAY_STRATEGY && 'allow_0dte' in engineOptions.value.riskDefaults) {
          hydratedRisk.allow_0dte = engineOptions.value.riskDefaults.allow_0dte
        }
        riskValues.value = hydratedRisk
      } else {
        riskValues.value = { ...engineOptions.value.riskDefaults }
      }
      if (state.value?.run?.horizon === 'multi_sleeve') {
        selectedMode.value = 'active'
        activeEngine.value = 'multi_sleeve'
        legacyEngine.value = 'classic'
        highRiskExplicitMaxPos.value = null
      } else if (runStrategy === HIGH_RISK_INTRADAY_STRATEGY) {
        selectedMode.value = 'legacy'
        legacyEngine.value = 'high_risk'
        const hr = state.value?.high_risk_intraday || state.value?.run?.high_risk_intraday
        if (hr && typeof hr === 'object') {
          if (hrCatalog.value.tiers.some(t => t.id === hr.tier)) highRiskTier.value = hr.tier
          if (Array.isArray(hr.strategies) && hr.strategies.length) highRiskStrategies.value = [...hr.strategies]
        }
        if (state.value?.run?.interval) highRiskInterval.value = normalizeAutomationInterval(state.value.run.interval)
        highRiskAllow0dte.value = Boolean(state.value?.run?.allow_0dte)
        const savedParams = state.value?.run?.params
        const custom = {}
        if (savedParams && typeof savedParams === 'object') {
          for (const key of HR_NUMERIC_PARAM_KEYS) {
            if (typeof savedParams[key] === 'number' && Number.isFinite(savedParams[key])) custom[key] = savedParams[key]
          }
        }
        highRiskCustomParams.value = custom
        const attachedExplicitMaxPos = Number(savedOverrides?.max_position_pct)
        highRiskExplicitMaxPos.value = Number.isFinite(attachedExplicitMaxPos) ? attachedExplicitMaxPos : null
      } else if (running === 'legacy') {
        selectedMode.value = 'legacy'
        legacyEngine.value = 'classic'
        highRiskExplicitMaxPos.value = null
      } else if (running === 'active') {
        selectedMode.value = 'active'
        activeEngine.value = 'swing_auto'
        legacyEngine.value = 'classic'
        highRiskExplicitMaxPos.value = null
      }
    }
  })

const summary = computed(() => {
  const book = props.portfolio
  const details = book.position_details ?? []
  const level = ['conservative', 'balanced', 'aggressive'].includes(book.risk_level) ? book.risk_level : 'balanced'
  const observed = state.value?.run?.book === book.id || state.value?.run?.book === undefined
  const risk = openStopRisk(observed ? state.value?.positions : [], book.value, details.map(item => item.symbol))
  const gains = details.filter(item => item.gain != null)
  const hrCap = runIsHighRisk.value
    ? Number(state.value?.high_risk_intraday?.max_open_stop_risk ?? effectiveHighRiskMetrics.value?.max_open_stop_risk)
    : (isHighRiskLegacy.value ? Number(effectiveHighRiskMetrics.value?.max_open_stop_risk) : null)
  const activeCap = tradeMode.value === 'active'
    ? STOP_RISK_CAPS[level]
    : (Number.isFinite(hrCap) && hrCap > 0 ? hrCap : null)
  const levelLabel = runIsHighRisk.value
    ? (hrCatalog.value.tiers.find(t => t.id === state.value?.high_risk_intraday?.tier)?.label || 'High-Risk')
    : (isHighRiskLegacy.value ? (activeHighRiskTier.value?.label || 'High-Risk') : (level[0].toUpperCase() + level.slice(1)))
  return {
    level: levelLabel,
    holdings: details.length,
    heat: risk.fraction == null ? '—' : formatPercentValue(risk.fraction),
    cap: activeCap != null ? formatPercentValue(activeCap) : '',
    over: activeCap != null && risk.fraction > activeCap,
    unknown: risk.unknown,
    open: details.length ? (gains.length ? gains.reduce((sum, item) => sum + Number(item.gain), 0) : null) : 0,
    total: Number.isFinite(Number(book.gain_loss)) && book.gain_loss != null ? Number(book.gain_loss) : null,
  }
})
const nextAction = computed(() => {
  if (guidedOptedIn.value) return 'Guided Investing active (automation disabled)'
  if (paused.value) return 'Review the paused run'
  if (active.value) return phase.value === 'waiting_open' || state.value?.run?.state === 'waiting_open' ? 'Wait for the open' : 'Watch for the next completed candle'
  if (riskInvalid.value) return 'Correct the risk settings'
  if (!symbols.value.length) return 'Add a ticker'
  if (isMultiSleeve.value) return 'Start Active (24h+) Multi-Sleeve'
  if (isHighRiskLegacy.value) return highRiskStrategies.value.length ? 'Start Legacy High-Risk Intraday' : 'Select at least one intraday strategy'
  if (!previewReady.value) return 'Preparing strategy preview'
  if (pending.value.length) return `Review ${pending.value.length} unconfirmed ticker${pending.value.length === 1 ? '' : 's'}, then start`
  return 'Start automation'
})
const reviewSummary = computed(() => isMultiSleeve.value
  ? 'Deterministic daily allocator (no LLM in entry path)'
  : isHighRiskLegacy.value
    ? 'Deterministic Tier-1 multi-strategy intraday (no LLM in entry path)'
    : `AI trade review ${aiReview.value ? 'on' : 'off'}`)

function switchPortfolio(id) {
  if (id === props.portfolio.id || busy.value || savingRisk.value || !props.portfolios.some(
    item => item.id === id && item.profile_id === props.profile.id)) return
  emit('select', id)
}
// Positions panel scope: the active portfolio or every portfolio of this account (saved per account).
const positionsScope=ref(readPositionsScope(props.profile.id))
const positionsAll=computed(()=>positionsScope.value===ALL_PORTFOLIOS)
const positionsChoice=computed(()=>positionsAll.value?ALL_PORTFOLIOS:props.portfolio.id)
function choosePositions(value){
  positionsScope.value=value===ALL_PORTFOLIOS?ALL_PORTFOLIOS:'current'
  writePositionsScope(props.profile.id,positionsScope.value)
  if(value!==ALL_PORTFOLIOS)switchPortfolio(value)
}
const allSort=ref({key:'marketValue',dir:'desc'})
const allPositions=computed(()=>aggregatePositions(props.portfolios??[]))
const allRows=computed(()=>sortPositionRows(allPositions.value.rows,allSort.value))
function sortAll(key){allSort.value=allSort.value.key===key?{key,dir:allSort.value.dir==='asc'?'desc':'asc'}:{key,dir:['symbol','portfolioName'].includes(key)?'asc':'desc'}}
const sortMark=key=>allSort.value.key===key?(allSort.value.dir==='asc'?' ↑':' ↓'):''
const usd=v=>v==null?'—':Number(v).toLocaleString('en-US',{style:'currency',currency:'USD'})
// Row actions act on the row's own portfolio: select it here (and in other tabs), then open its ticket.
function tradeRow(row){
  switchPortfolio(row.portfolioId)
  window.open(routeHref('live',{symbol:row.symbol})+'#manual-order','_blank','noopener')
}
function viewRow(row){
  positionsScope.value='current'
  writePositionsScope(props.profile.id,'current')
  switchPortfolio(row.portfolioId)
}
const allDecisions = ref(false)
try { allDecisions.value = localStorage.getItem('bullward-disclosure:desk-older-decisions') === 'open' } catch {}
watch(allDecisions, value => {
  try { localStorage.setItem('bullward-disclosure:desk-older-decisions', value ? 'open' : 'closed') } catch {}
})
const result=ref('')
const runInsights = computed(() => collectRunInsights(state.value, state.value?.run?.symbols ?? symbols.value))
const blockedRows = computed(() => runInsights.value.rows.filter(row => row.gates?.ok === false || row.sizing?.reason))
const flattenDeadlines = computed(() => [...new Set([
  runInsights.value.flattenAt,
  ...runInsights.value.rows.flatMap(row => [row.flattenAt, ...row.positions.map(position => position.flattenAt)]),
].filter(deadline => Number.isFinite(Date.parse(deadline))))])
const latestRefusals = computed(() => {
  const latest = new Map()
  for (const job of state.value?.jobs ?? []) {
    if (!latest.has(job.symbol)) latest.set(job.symbol, job)
  }
  return [...latest.values()].filter(job => job.reason && !job.fill_price &&
    !(job.status === 'no_order' && /^(No entry or exit signal from |Hold creates no order\.$)/.test(job.reason)),
  )
})
const flattenTime = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', dateStyle: 'short', timeStyle: 'short' })

const closedPeriod=ref('daily'), closedPositions=ref(null), closedError=ref('')
const signedUSD=new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',signDisplay:'exceptZero'})
let closedRead
async function loadClosed(){
  closedRead?.abort()
  const pending=new AbortController()
  closedRead=pending
  try {
    const query=new URLSearchParams({book:props.portfolio.id,period:closedPeriod.value})
    const data=await requestJson('/api/paper/closed?'+query,{signal:pending.signal})
    if(!pending.signal.aborted){closedPositions.value=data;closedError.value=''}
  } catch(e){
    if(!pending.signal.aborted) closedError.value=e.message
  }
}
watch(()=>props.portfolio.id,()=>{result.value='';closedPositions.value=null})
watch([()=>props.portfolio.id,closedPeriod,()=>props.portfolio.cash,()=>props.portfolio.gain_loss],loadClosed,{immediate:true})
async function liquidate(){
  const book=props.portfolio
  const url='/api/paper/'+book.id+'/ai-close'
  busy.value=true
  result.value=''
  try {
    const orders=await requestJson(url)
    if(book.id!==props.portfolio.id)return
    if(!orders.length){result.value='No remaining local AI automation purchases.';return}
    const lines=orders.map(o=>o.qty+' × '+contractLabel(o.code))
    if(!window.confirm(['Stop automation for '+book.name+' and sell these AI positions?',...lines,
      'Pending automated orders will be cancelled. Stocks wait for the next eligible trade. Options use the available bid. Some sales may fail.'].join('\n')))return
    result.value=(await postJson(url,{confirm:true,orders})).join(' · ')
    if(active.value){state.value.run.enabled=false;stopPolling()}
    emit('changed')
  }catch(e){result.value=e.message}
  finally{busy.value=false}
}
async function stop() {
  await runAction('stop')
}
onMounted(async()=>{
  loadEngineOptions()
  try { lists.value=await requestJson('/api/profiles/'+props.profile.id+'/watchlists') }
  catch(e) { error.value=e.message }
})
// Leaving the page does not stop a run: the backend keeps trading until Stop.
onBeforeUnmount(()=>{attachController?.abort();closedRead?.abort();recReadTracker.abort();recRefreshTracker.abort();disposed=true;stopPolling();emit('busy',false)})
</script>
<template>
  <div v-if="!section" class="page-heading automation-heading"><div><span class="eyebrow">Simulation · Regular session</span><h1>Paper Trade automation</h1>
    <p>Keeps running when this page is closed.</p></div>
    <strong role="status" class="auto-label" :class="{running: deskStatus.startsWith('Running')}">
      (AUTO TRADING) · {{ deskStatus }}
    </strong></div>
  <SpyComparison v-if="!section" :profile="profile" />
  <SchwabStatus v-if="!section" mode="compact"/>
  <div v-if="section" class="popout-titlebar automation-heading"><strong>{{ { setup: 'Automation setup', decisions: 'Latest decisions', positions: 'Account & positions', blotter: 'Portfolio blotter' }[section] }}</strong>
    <PortfolioSwitcher v-if="section !== 'positions'" class="popout-switch" compact hide-label label="Pop-out portfolio" :portfolios="portfolios"
                       :model-value="portfolio.id" :disabled="busy || savingRisk" @change="switchPortfolio" />
    <span role="status" class="auto-label" :class="{running: deskStatus.startsWith('Running')}">(AUTO TRADING) · {{ deskStatus }}</span></div>
  <div v-if="shows('setup')" class="automation-top-bar">
    <PortfolioSwitcher class="setup-portfolio" :portfolios="portfolios" :model-value="portfolio.id" :disabled="busy || savingRisk"
                       @change="switchPortfolio" />
    <div class="mode-switcher" role="group" aria-label="Automation mode" data-testid="automation-mode-switcher">
      <button v-for="[id, label] in MODES" :key="id" type="button" :data-mode="id" :aria-pressed="mode === id"
              :disabled="modeLocked(id)" @click="setMode(id)">{{ label }}<span v-if="runMode === id" class="mode-running-tag"> · {{ paused ? 'Paused' : 'Running' }}</span></button>
    </div>
  </div>
  <p v-if="shows('setup') && guidedOptedIn" role="status" class="mode-notice guided-lock-notice" data-testid="automation-guided-lock">
    <strong>Guided Investing ({{ guidedPlan.tier }}) is active on {{ portfolio.name }}.</strong>
    Regular automated trading is disabled while this portfolio is opted into Guided Investing.
    <a :href="guidedHref">Manage in Guided Investing →</a>
  </p>
  <p v-else-if="shows('setup') && modeConflict" role="status" class="mode-notice" data-testid="mode-conflict-notice">
    <strong>{{ portfolio.name }} is currently {{ paused ? 'paused in' : 'running' }} {{ runMode === 'legacy' ? 'Legacy' : 'Active (24h+)' }} automation.</strong>
    Stop that run or switch portfolios to start {{ mode === 'active' ? 'Active (24h+)' : 'Legacy' }} automation.
  </p>
  <dl v-if="shows('setup')" class="mode-summary" aria-label="Automation summary" data-testid="automation-summary">
    <div><dt>Status</dt><dd>{{ deskStatus }}</dd></div>
    <div><dt>Mode · risk</dt><dd>{{ runIsHighRisk || (tradeMode === 'legacy' && isHighRiskLegacy) ? 'Legacy · High-Risk Intraday' : tradeMode === 'legacy' ? 'Legacy' : isMultiSleeve ? 'Active · Multi-Sleeve' : 'Active (24h+)' }} · {{ summary.level }}</dd></div>
    <div><dt>Holdings</dt><dd>{{ summary.holdings }}</dd></div>
    <div class="heat" :class="{ over: summary.over }" data-testid="portfolio-heat">
      <dt>Portfolio heat <ExplainButton term="portfolio heat" section="Automation setup" /></dt>
      <dd>Open stop risk: {{ summary.heat }}<template v-if="summary.cap"> / {{ summary.cap }} cap</template>
        <small v-if="summary.unknown">{{ summary.unknown }} without a known stop</small></dd></div>
    <div><dt>Open P&amp;L</dt><dd :class="{ 'positive-change': summary.open > 0, 'negative-change': summary.open < 0 }">{{ summary.open == null ? '—' : signedUSD.format(summary.open) }}</dd></div>
    <div><dt>Total P&amp;L</dt><dd :class="{ 'positive-change': summary.total > 0, 'negative-change': summary.total < 0 }">{{ summary.total == null ? '—' : signedUSD.format(summary.total) }}</dd></div>
    <div class="next"><dt>Next</dt><dd>{{ nextAction }}</dd></div>
  </dl>
  <section v-if="pauseInfo && (shows('setup') || section === 'decisions')" class="panel tool-panel resume-card"
           aria-labelledby="resume-heading" data-testid="automation-resume-card">
    <h2 id="resume-heading">Automation paused · {{ portfolio.name }}</h2>
    <p>Paused by {{ pauseInfo.by }} on <time :datetime="pauseInfo.at">{{ pauseInfo.when }}</time> · {{ pauseInfo.elapsed }} elapsed</p>
    <p v-if="pauseInfo.reason">{{ pauseInfo.reason }}</p>
    <p>Exit rules continue to manage open positions. <ExplainButton term="protective exit" section="Automation pause" /></p>
    <ul class="resume-strategies" aria-label="Paused strategies by ticker">
      <li v-for="item in pauseStrategies" :key="item.symbol">
        <strong>{{ item.symbol }}</strong> · {{ item.watchOnly ? 'Watch-only' : item.strategies.join(', ') }}
      </li>
    </ul>
    <p v-if="checkingPause" role="status">Checking feasibility…</p>
    <div v-else-if="feasibility">
      <strong :data-tone="feasibility.tone" data-testid="automation-feasibility">{{ feasibility.label }}</strong>
      <ul v-if="feasibility.reasons.length || feasibility.changes.length">
        <li v-for="note in [...feasibility.reasons, ...feasibility.changes]" :key="note">{{ note }}</li>
      </ul>
      <dl v-if="feasibility.checks.some(check => check.status !== 'ok')">
        <template v-for="check in feasibility.checks.filter(check => check.status !== 'ok')" :key="check.key">
          <dt>{{ check.label }}</dt><dd>{{ check.detail }}</dd>
        </template>
      </dl>
      <ShowMore v-if="feasibility.checks.some(check => check.status === 'ok')" storage-key="desk-feasibility" label="Passed feasibility checks">
        <dl><template v-for="check in feasibility.checks.filter(check => check.status === 'ok')" :key="check.key">
          <dt>{{ check.label }}</dt><dd>{{ check.detail }}</dd>
        </template></dl>
      </ShowMore>
    </div>
    <p v-if="pauseError || (section === 'decisions' && error)" role="alert">{{ pauseError || error }}</p>
    <div class="automation-actions">
      <button v-if="feasibility?.canResume" type="button" class="primary-action" :disabled="busy"
              data-testid="automation-resume" @click="runAction('resume',{expected:feasibility.outcome})">{{ feasibility.resumeLabel }}</button>
      <button type="button" :disabled="busy || checkingPause" @click="checkPause">Check feasibility</button>
      <button type="button" :disabled="busy || checkingPause" @click="startFresh">Start fresh with these settings</button>
      <button type="button" :disabled="busy" @click="stop">Stop automation</button>
    </div>
  </section>
  <section v-if="shows('setup')" class="panel tool-panel automation-setup has-popout" :data-mode="mode">
    <button v-if="!section" type="button" class="quiet popout-button section-popout" aria-label="Pop out automation setup" title="Pop out automation setup" @click="popOut('setup')">↗</button>
    <div class="setup-col setup-config">
    <section class="auto-horizon-card" data-testid="auto-horizon-card" aria-labelledby="auto-horizon-heading">
      <template v-if="mode === 'active'">
        <div class="heading-row">
          <h3 id="auto-horizon-heading">
            <template v-if="isMultiSleeve">Active (24h+) · Multi-Sleeve (Daily)</template>
            <template v-else-if="horizonMode === 'auto'">Auto Horizon · Swing (24h+)</template>
            <template v-else>Pinned Horizon · {{ getHorizon(horizon).label }}</template>
          </h3>
          <ExplainButton term="horizon" section="Automation setup" />
        </div>
        <div class="engine-picker" role="group" aria-label="Active strategy engine" data-testid="active-engine-picker">
          <button type="button" class="quiet" data-testid="engine-multi-sleeve" :aria-pressed="activeEngine === 'multi_sleeve'"
                  :disabled="active || busy || savingRisk || guidedOptedIn" @click="setActiveEngine('multi_sleeve')">Multi-Sleeve (24h+ daily)</button>
          <button type="button" class="quiet" data-testid="engine-swing-auto" :aria-pressed="activeEngine === 'swing_auto'"
                  :disabled="active || busy || savingRisk || guidedOptedIn" @click="setActiveEngine('swing_auto')">Auto-Horizon · Swing</button>
        </div>
        <p v-if="isMultiSleeve" class="active-engine-note" data-testid="multi-sleeve-summary">
          Causal daily allocator over the 37-ticker universe: cross-sectional momentum, sector-relative mean reversion, and SGOV/SHY defensive rotation. Enforces a 24h minimum hold (hard stops and adverse news always override), {{ summary.cap || '7.0%' }} aggregate stop-risk cap, and 2-trading-day FOMC/earnings blackout.
        </p>
        <div class="overnight-row">
        <label class="overnight-toggle">
          <input
            type="checkbox"
            :checked="true"
            disabled
            data-testid="allow-overnight-toggle"
          >
          <span>
            <strong>Hold positions overnight (24h+ required)</strong>
          </span>
        </label>
        <ExplainButton term="overnight hold" section="Automation setup" />
        </div>
        <p class="exit-cutoff">
          Active (24h+) holds overnight with hard stops and trailing exits always active. Switch to <strong>Legacy</strong> for same-day, scalp, intraday, or 0DTE option runs.
        </p>
        <label v-if="isMultiSleeve && !portfolio.webull" class="overnight-toggle experimental-options-toggle">
          <input type="checkbox" v-model="multiDayOptionsSleeve" :disabled="active || busy || savingRisk || guidedOptedIn" data-testid="multi-day-options-sleeve">
          <span>Experimental 30–60 DTE options sleeve <small>(paper only, full-premium sizing, off by default)</small></span>
        </label>
        <ShowMore v-if="!isMultiSleeve && horizonMode === 'pinned'" class="horizon-override" storage-key="desk-pinned-horizon" label="Pinned swing horizon" advanced
                  :default-open="true" data-testid="advanced-horizon-override">
          <div class="override-body">
            <div class="override-mode-bar" role="group" aria-label="Horizon mode">
              <button type="button" class="quiet" :aria-pressed="horizonMode === 'auto'" :disabled="active || busy || savingRisk"
                      data-testid="horizon-mode-auto" @click="setHorizonMode('auto')">Auto (Swing)</button>
              <button type="button" class="quiet" :aria-pressed="horizonMode === 'pinned'" :disabled="active || busy || savingRisk"
                      data-testid="horizon-mode-pinned" @click="setHorizonMode('pinned')">Pin single horizon</button>
            </div>
            <HorizonPicker :model-value="horizon" :options="activeHorizonOptions" :disabled="active || busy || savingRisk" @update:model-value="pickHorizon" />
            <label class="override-interval">Candle interval
              <select v-model="interval" :disabled="active || busy || savingRisk" data-testid="automation-interval">
                <option v-for="item in activeIntervalChoices" :key="item.value" :value="item.value">{{ item.label }}</option>
              </select>
            </label>
          </div>
        </ShowMore>
      </template>
      <template v-else>
        <div class="heading-row">
          <h3 id="auto-horizon-heading">
            <template v-if="isHighRiskLegacy">Legacy · High-Risk Intraday &amp; Scalp (Custom)</template>
            <template v-else-if="horizonMode === 'auto'">Auto Horizon · Scalp, Intraday &amp; Swing (Legacy)</template>
            <template v-else>Pinned Horizon · {{ getHorizon(horizon).label }} (Legacy)</template>
          </h3>
          <ExplainButton term="horizon" section="Automation setup" />
        </div>
        <div class="engine-picker" role="group" aria-label="Legacy strategy engine" data-testid="legacy-engine-picker">
          <button type="button" class="quiet" data-testid="legacy-engine-classic" :aria-pressed="legacyEngine === 'classic'"
                  :disabled="active || paused || busy || savingRisk || guidedOptedIn" @click="setLegacyEngine('classic')">Classic Legacy (Auto / Pinned)</button>
          <button type="button" class="quiet" data-testid="legacy-engine-high-risk" :aria-pressed="legacyEngine === 'high_risk'"
                  :disabled="active || paused || busy || savingRisk || guidedOptedIn" @click="setLegacyEngine('high_risk')">High-Risk Intraday (Custom)</button>
        </div>
        <template v-if="isHighRiskLegacy">
          <div class="hr-panel" data-testid="high-risk-intraday-panel">
            <div class="hr-row-head">
              <span class="hr-label">Aggression tier</span>
              <div class="engine-picker hr-tiers" role="group" aria-label="High-risk aggression tier">
                <button v-for="t in hrCatalog.tiers" :key="t.id" type="button" class="quiet"
                        :data-testid="'hr-tier-' + t.id" :aria-pressed="highRiskTier === t.id"
                        :disabled="active || paused || busy || savingRisk || guidedOptedIn"
                        @click="pickHighRiskTier(t.id)">{{ t.label }}</button>
              </div>
            </div>
            <table v-if="effectiveHighRiskMetrics" class="hr-metrics" aria-label="High-risk tier parameters" data-testid="hr-tier-metrics">
              <tbody>
                <tr><th>Risk / trade</th><td>{{ formatPercentValue(effectiveHighRiskMetrics.risk_pct) }}</td><th>Confluence cap</th><td>{{ formatPercentValue(effectiveHighRiskMetrics.max_confluence_risk_pct) }}</td></tr>
                <tr><th>Max position</th><td>{{ formatPercentValue(effectiveHighRiskMetrics.max_position_pct) }}</td><th>Max open</th><td>{{ effectiveHighRiskMetrics.max_positions }}</td></tr>
                <tr><th>Stop-risk cap</th><td>{{ formatPercentValue(effectiveHighRiskMetrics.max_open_stop_risk) }}</td><th>Daily loss cap</th><td>{{ formatPercentValue(effectiveHighRiskMetrics.daily_loss_limit) }}</td></tr>
                <tr><th>Cooldown</th><td>{{ effectiveHighRiskMetrics.reentry_cooldown_minutes }}m + 1 bar</td><th>Cluster cap</th><td>{{ effectiveHighRiskMetrics.cluster_cap }}</td></tr>
              </tbody>
            </table>
            <div class="hr-controls">
              <label>Candle interval
                <select v-model="highRiskInterval" :disabled="active || paused || busy || savingRisk || guidedOptedIn" data-testid="hr-interval">
                  <option v-for="item in hrIntervalChoices" :key="item.value" :value="item.value">
                    {{ item.label }} ({{ ['1m', '5m'].includes(item.value) ? 'Scalp' : 'Intraday' }})
                  </option>
                </select>
              </label>
              <label>Instrument
                <select v-model="options" :disabled="active || paused || busy || savingRisk || guidedOptedIn" data-testid="hr-instrument">
                  <option :value="false">Shares (long only)</option>
                  <option :value="true">Options (CALL / PUT)</option>
                  <option value="both">Shares + options</option>
                </select>
              </label>
              <label v-if="options" class="hr-0dte">
                <input type="checkbox" v-model="highRiskAllow0dte" :disabled="active || paused || busy || savingRisk || guidedOptedIn" data-testid="hr-allow-0dte">
                <span>Allow 0DTE <small>(flattens 15:30 ET)</small></span>
              </label>
            </div>
            <div class="hr-strategies">
              <div class="hr-row-head">
                <span class="hr-label">Custom Tier-1 playbooks ({{ highRiskStrategies.length }}/{{ hrCatalog.strategies.length }})</span>
                <button v-if="highRiskStrategies.length < hrCatalog.strategies.length" type="button" class="quiet hr-select-all"
                        :disabled="active || paused || busy || savingRisk" @click="selectAllHighRiskStrategies">Select all</button>
              </div>
              <div class="hr-strat-list">
                <label v-for="strat in hrCatalog.strategies" :key="strat.id" class="hr-strat-item">
                  <input type="checkbox" :checked="highRiskStrategies.includes(strat.id)"
                         :data-testid="'hr-strategy-' + strat.id"
                         :disabled="active || paused || busy || savingRisk || guidedOptedIn"
                         @change="toggleHighRiskStrategy(strat.id)">
                  <span><strong>{{ strat.label }}</strong><small>{{ strat.description }}</small></span>
                </label>
              </div>
              <p v-if="!highRiskStrategies.length" role="alert" class="hr-warn">Select at least one strategy to start.</p>
            </div>
            <p class="hr-notice">
              <strong>Paper-only high risk</strong> · Pure Python Tier-1 entries (no LLM in hot path). Enforces Level 1 quote/spread gates, dollar-risk ATR stops, aggregate open stop-risk cap, session daily-loss circuit breaker, and mandatory same-day flatten (15:55 ET stocks · 15:30 ET 0DTE options).
            </p>
          </div>
        </template>
        <template v-else>
        <div class="overnight-row">
        <label class="overnight-toggle">
          <input
            type="checkbox"
            v-model="allowOvernight"
            :disabled="active || busy || savingRisk || guidedOptedIn"
            data-testid="allow-overnight-toggle"
          >
          <span>
            <strong>Hold swing positions overnight</strong>
          </span>
        </label>
        <ExplainButton term="overnight hold" section="Automation setup" />
        </div>
        <p class="exit-cutoff">
          {{ !allowOvernight ? 'Same-day only. Swing is off.' : 'Scalp and intraday close the same day.' }}
          <ExplainButton term="flat by close" section="Automation setup" />
        </p>
        <div class="legacy-frame" role="group" aria-label="Legacy controls">
          <p><strong>Legacy</strong> Scalp, intraday, options and same-day runs.</p>
        <ShowMore class="horizon-override" storage-key="desk-pinned-horizon" label="Pin one horizon (scalp and intraday are Legacy)" advanced
                  :default-open="horizonMode === 'pinned'" data-testid="advanced-horizon-override">
          <div class="override-body">
            <div class="override-mode-bar" role="group" aria-label="Horizon mode">
              <button type="button" class="quiet" :aria-pressed="horizonMode === 'auto'" :disabled="active || busy || savingRisk"
                      data-testid="horizon-mode-auto" @click="setHorizonMode('auto')">Auto (All Horizons)</button>
              <button type="button" class="quiet" :aria-pressed="horizonMode === 'pinned'" :disabled="active || busy || savingRisk"
                      data-testid="horizon-mode-pinned" @click="setHorizonMode('pinned')">Pin single horizon</button>
            </div>
            <template v-if="horizonMode === 'pinned'">
              <HorizonPicker :model-value="horizon" :disabled="active || busy || savingRisk" @update:model-value="pickHorizon" />
              <label class="override-interval">Candle interval
                <select v-model="interval" :disabled="active || busy || savingRisk" data-testid="automation-interval">
                  <option v-for="item in intervalChoices" :key="item.value" :value="item.value">{{ item.label }}</option>
                </select>
              </label>
            </template>
          </div>
        </ShowMore>
        </div>
        </template>
      </template>
    </section>
    <p v-if="restoreNote" class="options-note" data-testid="restore-note">{{ restoreNote }}</p>
    <Recommendations
      v-if="!isMultiSleeve && !isHighRiskLegacy"
      :horizon="effectiveHorizonLabel"
      :symbol="primarySymbol"
      :recommendations="recommendations"
      :loading="recommendationsLoading"
      :refreshing="recommendationsRefreshing"
      :refresh-progress="recommendationsRefreshProgress"
      :refresh-error="recommendationsRefreshError"
      :disabled="active || busy || savingRisk"
      :selections="selections"
      :selection-loading="previewLoading"
      :selection-error="previewError"
      :calls-per-hour="active && runIsAuto ? null : preview.callsPerHour"
      :live="active && runIsAuto"
      :paused="paused"
      :ai-preview="previewAi"
      :ai-review="active ? !!state?.run?.ai_review : aiReview"
      :checking="checking"
      :confirming="confirming"
      @refresh="refreshRecommendations()"
      @refresh-symbols="refreshRecommendations"
      @fetch-symbols="list => refreshRecommendations(list, { fetchHistory: true })"
      @preview-ai="loadPreview(true)"
      @recheck="recheck"
      @confirm="confirmSelection"
      @confirm-all="confirmSelections"
    />
    <div v-if="riskInvalid" class="decision-notices" role="alert">
      <strong>Correct the risk settings before starting.</strong>
      <ul><li v-for="(message, field) in riskCheck.errors" :key="field">{{ riskDisplayLabel(field, engineOptions.riskDefaults[field]) }} · {{ message }}</li></ul>
    </div>
    <p v-if="optionsError" class="options-note">{{ optionsError }}</p>
    <div class="risk-heading">
      <strong>Risk controls</strong>
      <span>Correlated cluster cap <ExplainButton term="correlated cluster cap" section="Automation setup" /></span>
    </div>
    <AutomationAdvanced v-model="riskValues" :summary="reviewSummary" :news-mode="newsMode" :news-available="engineOptions.newsAvailable" @update:news-mode="setNewsMode" @gate-saved="onGateSaved" :defaults="engineOptions.riskDefaults" :loaded="engineOptions.loaded && Object.keys(engineOptions.riskDefaults).length>0" :disabled="active || busy">
      <section class="drawer-section" data-testid="automation-review-disclosure">
        <h4>AI trade review</h4>
        <p v-if="isMultiSleeve" data-testid="multi-sleeve-ai-note">
          Multi-Sleeve uses deterministic daily signals, ATR stops, and risk caps with no LLM in the entry path. AI trade review and supervisor toggles apply to Auto-Horizon Swing and Legacy runs.
        </p>
        <p v-else-if="isHighRiskLegacy" data-testid="high-risk-ai-note">
          High-Risk Intraday runs deterministically in Tier 1 (pure Python) with zero LLM latency in the entry path, supporting both shares and options with hard ATR stops and same-day flatten.
        </p>
        <fieldset v-else :disabled="active || busy" class="tool-form engine-toggles">
          <label class="toggle"><input type="checkbox" v-model="aiReview" data-testid="automation-ai-review">
            <span>AI trade review<small>{{ aiReview ? 'On. Signals are checked by AI before an order.' : 'Off. Signals trade directly. Options need review.' }}</small></span></label>
          <label class="toggle"><input type="checkbox" v-model="supervisor" :disabled="!aiReview" data-testid="automation-supervisor">
            <span>AI supervisor<small>{{ !aiReview ? 'Needs AI trade review.' : supervisor ? 'On. Also reviews market regime, strategy and news.' : 'Off.' }}</small></span></label>
        </fieldset>
      </section>
      <section class="drawer-section">
        <h4>Strategy selection</h4>
        <p data-testid="automation-selection-note">Strategies and timeframes are chosen per ticker. Open positions come first, then High-focus tickers. A strategy that has not passed historical tests needs your confirmation.</p>
      </section>
      <section class="drawer-section">
        <h4>Horizon and exits</h4>
        <p v-if="horizonMode === 'pinned'">Locked to {{ getHorizon(horizon).label }} ({{ interval }} bars).</p>
        <p v-if="!allowOvernight">Same-day only. Positions close before the regular session ends.</p>
        <p v-else-if="tradeMode === 'active'">Swing positions may be held overnight. Stops and exit rules apply at all times.</p>
        <p v-else>Swing positions may hold overnight; scalp and intraday close by the session end. Multi-day options flatten at 15:30 ET one trading day before expiry; 0DTE at 15:30–15:45 ET.</p>
      </section>
      <section class="drawer-section">
        <h4>Risk rules</h4>
        <p>Risk level is saved for {{ portfolio.name }} and applies to new entries, including during a run. Open orders do not change.</p>
      </section>
      <section v-if="aiReview && options" class="drawer-section" data-testid="automation-option-notes">
        <h4>Options rules</h4>
        <p v-if="options==='both'">The AI compares shares and long options: at most one order per ticker per candle, or none.</p>
        <p>Long options only. Up signals open calls, down signals open puts. Near-money contracts expiring after today; 100 shares each. Size follows risk level, premium stop and position cap.</p>
      </section>
      <section class="drawer-section">
        <h4>Execution and restarts</h4>
        <p v-if="aiReview">No AI review runs on candles without a signal. After a restart the last outcome is reviewed; missed signals are never replayed.</p>
        <p v-else>Entries are sized from portfolio equity. A position exits on the sell signal of the strategy that opened it.</p>
        <p v-if="!portfolio.webull && !(aiReview && options)">Orders fill on a later eligible trade.</p>
        <p v-if="portfolio.webull">Webull PaperTrade: the same signal, quote, sizing and exit checks, sent as DAY limit orders. Last sync {{ new Date(portfolio.synced).toLocaleString() }}.</p>
      </section>
    </AutomationAdvanced>
    <div v-if="!isHighRiskLegacy" class="risk-settings">
      <label>Risk per entry<select data-testid="automation-risk-level" :value="portfolio.risk_level" :disabled="savingRisk || busy" @change="setRisk">
        <option value="conservative">Conservative</option><option value="balanced">Balanced</option>
        <option value="aggressive">Aggressive</option>
      </select></label>
      <label v-if="mode === 'legacy' && aiReview">Trade instrument<select v-model="options" :disabled="active||busy||guidedOptedIn">
        <option :value="false">Shares</option><option :value="true">Options · Legacy</option><option value="both">Shares + options · Legacy</option>
      </select></label>
      <div data-testid="automation-risk-help">{{ riskHelp }}
        <small v-if="preferredRiskPercent != null" data-testid="preferred-risk-hint">Account preference: {{ preferredRiskPercent }}% per trade. Not applied; set it under Technical details.</small>
      </div>
    </div>
    <div v-if="(aiReview || isHighRiskLegacy) && options && isSmallPortfolio" class="small-portfolio-warning" data-testid="small-portfolio-options-warning" role="region" aria-label="Small portfolio options warning">
      <div class="small-warning-head">
        <strong><span aria-hidden="true">⚠</span> Small portfolio ({{ usd(portfolio.value) }} &lt; {{ usd(smallPortfolioThreshold) }}) · Options risk warning</strong>
      </div>
      <p>
        Under {{ usd(smallPortfolioThreshold) }}, normal sizing usually allows <strong>0 contracts</strong>. One contract (100 shares) concentrates much more risk.
      </p>
      <label class="small-override-label">
        <input
          type="checkbox"
          v-model="smallPortfolioOptionsOverride"
          :disabled="active || busy"
          data-testid="small-portfolio-options-override"
        >
        <span>Allow <strong>1-contract</strong> entries when cash covers it, up to 50% of equity. Stops, spread checks, loss limit and expiry flatten stay on.</span>
      </label>
    </div>
    <p v-if="(aiReview || isHighRiskLegacy) && options" class="action-note">Sandbox quotes may be delayed. Options flatten at 15:30 ET the day before expiry; 0DTE at 15:30–15:45 ET.</p>
    <p v-if="portfolio.webull" class="action-note"><b>Webull PaperTrade</b> · Stop leaves submitted orders at Webull. Manage them there.</p>
    </div>
    <div class="setup-col setup-run">
    <div v-if="!isMultiSleeve && !isHighRiskLegacy && pending.length" class="gate-warning-banner" data-testid="failing-strategy-banner">
      <div id="start-gate-warning" role="alert">
        <div class="gate-warning-head">
          <strong><span aria-hidden="true">⚠</span> {{ pending.length }} ticker{{ pending.length === 1 ? ' has' : 's have' }} no strategy that passes the full validation bar</strong>
          <ExplainButton term="evidence gate" section="Automation setup" />
        </div>
        <p>Unconfirmed tickers start watch-only: signals shown, no entries. Confirm to trade them on paper anyway.</p>
        <ul class="gate-failing-checks" aria-label="Proposed strategies needing confirmation">
          <li v-for="item in pending" :key="item.symbol">
            <span aria-hidden="true">{{ item.verdict === 'Fail' ? '✗' : '!' }}</span> <strong>{{ item.verdict }}</strong> · {{ item.symbol }} · {{ item.label }}<template v-if="item.reasons.length">: {{ item.reasons.join(item.verdict === 'Fail' ? ', ' : ' ') }}</template>
          </li>
        </ul>
      </div>
      <label class="gate-confirm-label">
        <input type="checkbox" v-model="confirmProposals" :disabled="active || busy" data-testid="gate-acknowledge-checkbox">
        <span>I understand {{ pendingSymbols }} did not pass (or were never tested against) the full validation bar and want to trade the proposed strategies on paper anyway.</span>
      </label>
    </div>
    <p v-if="!portfolio.webull && !((aiReview || isHighRiskLegacy) && options)" class="action-note">Stop any active run before starting a new one. Stopping cancels pending automated orders.</p>
    <div class="automation-actions">
    <button v-if="previous&&!active" :disabled="busy" @click="restore">Restore last settings</button>
    <button class="primary-action" :disabled="active || busy || savingRisk || guidedOptedIn || !symbols.length || symbols.length>universeCatalog.max_symbols || invalid.length || riskInvalid || !startReady" :aria-describedby="!isMultiSleeve && !isHighRiskLegacy && pending.length ? 'start-gate-warning' : undefined" data-testid="automation-start" @click="start()">{{portfolio.webull?'Start Webull paper automation':isMultiSleeve?'Start Active (24h+) Multi-Sleeve':isHighRiskLegacy?'Start High-Risk Intraday':'Start automation'}}</button>
    <button v-if="!paused" :disabled="!active || busy" @click="runAction('pause')">Pause automation</button>
    <button v-if="!paused" :disabled="!active || busy" @click="stop">Stop automation</button>
    <button v-if="!portfolio.webull" :disabled="busy" @click="liquidate">Liquidate AI positions…</button>
    <small v-else>Close Webull positions individually. Broker history may omit manual trades.</small>
    </div>
    <p role="status" v-if="result">{{result}}</p>
    <p role="status" v-if="shownConfirmFeedback?.result" data-testid="confirm-result">{{ shownConfirmFeedback.result }}</p>
    <p role="alert" v-if="shownConfirmFeedback?.problems" data-testid="confirm-problems">{{ shownConfirmFeedback.problems }}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="symbols.length" class="chart-links" aria-label="Open charts">
      <small>Open chart:</small>
      <a v-for="s in symbols" :key="s" target="_blank" rel="noopener" :href="'/?source=live&session=RTH&symbol='+encodeURIComponent(s)">{{ s }} ↗</a>
    </div>
    <UniversePicker
      v-model="universeState"
      :catalog="universeCatalog"
      :held-symbols="heldSymbols"
      :holdings-map="holdings"
      :watchlists="lists"
      :scorecard-coverage="engineOptions.scorecardCoverage"
      :disabled="active || busy || savingRisk"
    />
    </div>
  </section>
  <AccountAutomations v-if="shows('setup')" :portfolios="portfolios" :profile-id="profile.id"
                      :selected="portfolio.id" :disabled="busy || savingRisk" @select="switchPortfolio" />
  <StandingAutomation v-if="shows('setup')" :run="state?.run" :profile="profile?.id" :book="portfolio.id"
                      :webull="!!portfolio.webull" :guided-locked="guidedOptedIn" :loss-reason="lossEvent?.reason" @changed="emit('changed')" />
  <p v-if="shows('setup') && state?.run?.id" class="performance-link">
    <a :href="routeHref('performance', { run: state.run.id })" data-testid="automation-performance-link">Performance journal for this run →</a>
    Trades, excursions, daily reviews and skipped entries.
  </p>
  <p v-if="section === 'decisions' && !state" class="panel tool-panel" role="status">No automation run is being observed for {{ portfolio.name }}. Decisions appear here once a run starts.</p>
  <section v-if="state && shows('decisions')" class="panel tool-panel has-popout automation-decisions">
    <button v-if="!section" type="button" class="quiet popout-button section-popout" aria-label="Pop out latest decisions" title="Pop out latest decisions" @click="popOut('decisions')">↗</button>
    <h3>Latest decisions <ExplainButton term="uncertain order" section="Latest decisions" /></h3>
    <p>{{ portfolio.name }} · Available cash {{ Number(state.account.cash).toLocaleString('en-US',{style:'currency',currency:'USD'}) }}</p>
    <p v-if="!state.jobs.length && phase === 'running'">Waiting for a newly completed candle.</p>
    <ul v-if="blockedRows.length || latestRefusals.length" class="decision-notices" aria-label="Entry refusals and order outcomes">
      <li v-for="row in blockedRows" :key="'gate-' + row.symbol">
        <strong>{{ row.symbol }}</strong>
        <span v-if="row.gates?.ok === false"> · Blocked<span v-for="(reason, i) in row.gates.reasons" :key="i"> · {{ reason.code }} {{ reason.message }}</span></span>
        <span v-if="row.sizing?.reason"> · {{ row.sizing.reason }}</span>
      </li>
      <li v-for="job in latestRefusals" :key="job.id"><strong>{{ job.symbol }}</strong> · {{ job.status }} · {{ job.reason }}</li>
    </ul>
    <p v-if="section === 'decisions' && lossEvent" class="decision-notices" role="status">Daily loss limit reached. {{ lossEvent.reason }} Exits remain active.</p>
    <p v-for="position in state.positions?.filter(item => item.sizing?.exit_alert?.message) ?? []"
       :key="position.id" class="decision-notices" role="status">{{ position.symbol }} · {{ position.sizing.exit_alert.message }}</p>
    <p v-for="deadline in flattenDeadlines" :key="deadline" class="exit-cutoff">
      Option flatten · <time :datetime="deadline">{{ flattenTime.format(new Date(deadline)) }} ET</time>
    </p>
    <ShowMore storage-key="desk-decisions" label="Technical details · exits and history" data-testid="automation-decisions-disclosure">
    <div data-testid="automation-engine-disclosure">
      <strong>Protective exits <ExplainButton term="protective exit" section="Latest decisions" /></strong>
      <AutomationInsights :state="state" :symbols="state.run.symbols ?? symbols"/>
    </div>
    <ol v-if="history.length" class="run-events" aria-label="Automation run history">
      <li v-for="event in history" :key="event.key">
        <strong>{{ event.text }}</strong> · {{ event.when }}<p v-if="event.detail">{{ event.detail }}</p>
      </li>
    </ol>
    <div v-if="state.jobs.length" class="table-scroll"><table><thead><tr><th>Candle UTC</th><th>Stock</th><th>Signal</th><th>Decision</th><th>Outcome</th></tr></thead>
      <tbody><tr v-for="j in (allDecisions ? state.jobs : state.jobs.slice(0,5))" :key="j.id"><td>{{ j.candle }}</td><td>{{ j.symbol }}</td><td>{{ j.crossover || '—' }}<small v-if="j.signal_label && j.crossover" class="signal-label"> · {{ j.signal_label }}</small></td>
        <td>{{ j.proposal || j.action || '—' }} {{ j.verdict }}<span v-if="j.capture?.source === 'server'" class="capture-badge">Server chart</span><details v-if="j.handoff"><summary>Restart handoff</summary>
          Last cutoff {{j.handoff.last_cutoff}} · {{j.handoff.status}} · {{j.handoff.outcome}}
          <p>{{j.handoff.observed_minutes}} recorded minutes across {{j.handoff.elapsed_minutes}} elapsed · {{j.handoff.crossover_count}} crossovers
          <span v-if="j.handoff.change_percent!=null"> · {{j.handoff.change_percent}}%</span></p>{{j.handoff.coverage}}
        </details><details v-if="j.explanation"><summary>Evidence</summary>{{ j.explanation }}</details></td>
        <td>{{ j.status }} · {{ j.fill_price || j.reason }}</td></tr></tbody></table></div>
    <button v-if="state.jobs.length > 5" type="button" :aria-expanded="allDecisions" @click="allDecisions = !allDecisions">
      {{ allDecisions ? 'Show less' : 'Show more (' + (state.jobs.length - 5) + ')' }}
    </button>
    </ShowMore>
  </section>
  <div v-if="shows('positions') || section === 'blotter'" class="portfolio-grid" :class="{ 'blotter-only': section === 'blotter' }">
    <PaperAccount :key="portfolio.id" :portfolio-name="portfolio.name" :portfolio-summary="portfolio"
                  :book="portfolio.id" :symbol="portfolio.ticker" live history-only>
      <template v-if="!section" #actions>
        <button type="button" class="quiet popout-button" aria-label="Pop out portfolio blotter" title="Pop out portfolio blotter" @click="popOut('blotter')">↗</button>
      </template>
    </PaperAccount>
    <div v-if="section !== 'blotter'" class="positions-column">
      <aside class="panel tool-panel positions" aria-labelledby="positions-heading">
        <h2 id="positions-heading">Positions <small>{{ positionsAll ? allPositions.totals.positions : portfolio.position_details.length }}</small>
          <button v-if="!section" type="button" class="quiet popout-button" aria-label="Pop out account and positions" title="Pop out account and positions" @click="popOut('positions')">↗</button></h2>
        <PortfolioSwitcher class="positions-switch" compact label="Show positions for" aria-label="Positions portfolio" include-all
                           :portfolios="portfolios" :model-value="positionsChoice" :disabled="busy" @change="choosePositions" />
        <div v-if="positionsAll" class="all-positions" data-testid="all-positions">
          <dl class="all-totals">
            <div><dt>Mkt value</dt><dd>{{ usd(allPositions.totals.marketValue) }}</dd></div>
            <div><dt>Open P&amp;L</dt><dd :class="{ 'positive-change': allPositions.totals.gain > 0, 'negative-change': allPositions.totals.gain < 0 }">
              {{ allPositions.totals.gain.toLocaleString('en-US',{style:'currency',currency:'USD',signDisplay:'exceptZero'}) }}<template v-if="allPositions.totals.gainPct != null"> ({{ dayChange(allPositions.totals.gainPct) }})</template></dd></div>
            <div><dt>Books</dt><dd>{{ allPositions.totals.portfolios }} / {{ portfolios.length }} <AutomationBadge :counts="automationCounts(portfolios)" /></dd></div>
          </dl>
          <div class="all-sort" role="group" aria-label="Sort all positions">
            <span>Sort</span>
            <button v-for="[key,label] in [['marketValue','Value'],['gain','P&L'],['symbol','Symbol'],['portfolioName','Portfolio']]" :key="key"
                    type="button" :aria-pressed="allSort.key===key" @click="sortAll(key)">{{ label }}{{ sortMark(key) }}</button>
          </div>
          <p v-if="!allRows.length">No open positions in any portfolio.</p>
          <ul v-else>
            <li v-for="row in allRows" :key="row.key">
              <div>
                <strong v-if="row.isOption" :title="row.symbol">{{ contractLabel(row.symbol) }}</strong>
                <a v-else :href="'/?source=live&symbol='+encodeURIComponent(row.symbol)" target="_blank" rel="noopener">{{ row.symbol }} ↗</a>
                <small>{{ row.shares.toLocaleString('en-US') }} {{ row.isOption ? (row.shares === 1 ? 'contract' : 'contracts') : row.shares === 1 ? 'share' : 'shares' }}</small>
                <span class="row-book" :data-kind="row.kind.id" :title="row.kind.label + ' · ' + row.portfolioName">
                  <img v-if="row.kind.id==='webull_paper'" class="webull-logo" src="/webull.png" alt=""><i v-else aria-hidden="true">{{ row.portfolioSymbol }}</i>{{ row.portfolioName }}
                  <AutomationBadge :automation="row.automation" dot-only />
                </span>
              </div>
              <div class="valuation">
                <strong>{{ usd(row.marketValue) }}</strong>
                <small v-if="!row.priced">At cost</small>
                <small v-else :class="{ 'positive-change': row.gain>0, 'negative-change': row.gain<0 }">
                  {{ Number(row.gain).toLocaleString('en-US',{style:'currency',currency:'USD',signDisplay:'exceptZero'}) }} open P&amp;L
                </small>
                <span class="row-actions">
                  <button v-if="!row.isOption" type="button" class="quiet" :aria-label="'Trade ' + row.symbol + ' in ' + row.portfolioName" @click="tradeRow(row)">Trade</button>
                  <button type="button" class="quiet" :aria-label="'View ' + row.portfolioName" @click="viewRow(row)">View</button>
                </span>
              </div>
            </li>
          </ul>
        </div>
        <p v-else-if="!portfolio.position_details.length">No open positions.</p>
        <ul v-else>
          <li v-for="item in portfolio.position_details" :key="item.symbol">
            <div>
              <strong v-if="item.instrument==='OPTION'" :title="item.symbol">{{contractLabel(item.symbol)}}</strong><a v-else :href="'/?source=live&symbol='+encodeURIComponent(item.symbol)" target="_blank" rel="noopener">{{ item.symbol }} ↗</a>
              <small>{{ item.shares.toLocaleString('en-US') }} {{ item.instrument==='OPTION'?'contracts':item.shares === 1 ? 'share' : 'shares' }}</small>
              <button v-if="item.instrument!=='OPTION'" type="button" class="quiet position-chart-toggle" :aria-pressed="chartSymbol === item.symbol"
                      :title="'Chart ' + item.symbol + ' with its entry, stop, target and fills'" data-testid="position-chart-toggle"
                      @click="chartSymbol = chartSymbol === item.symbol ? '' : item.symbol">Chart</button>
            </div>
            <div class="valuation">
              <strong>{{ (Number(item.basis) + Number(item.gain)).toLocaleString('en-US', {style:'currency',currency:'USD'}) }}</strong>
              <small v-if="item.gain == null">At cost</small>
              <small v-else :class="{ 'positive-change': Number(item.gain)>0, 'negative-change': Number(item.gain)<0 }">
                {{ Number(item.gain).toLocaleString('en-US', {style:'currency',currency:'USD',signDisplay:'exceptZero'}) }} open P&amp;L
              </small>
            </div>
          </li>
        </ul>
        <small v-if="!positionsAll && portfolio.estimated">Some values use imported prices or cost until a market price is available.</small>
        <SymbolChart v-if="!positionsAll && chartSymbol" :key="portfolio.id + chartSymbol" class="position-chart" :symbol="chartSymbol"
                     :book="portfolio.webull ? null : portfolio.id" :book-name="portfolio.name" :automation-book="portfolio.id" :details="portfolio.position_details" />
      </aside>
      <section class="panel tool-panel positions closed-positions" aria-labelledby="closed-positions-heading">
        <div class="closed-heading">
          <h2 id="closed-positions-heading">Closed Positions <small>{{ closedPositions?.items.length ?? 0 }}</small></h2>
          <select v-model="closedPeriod" aria-label="Closed positions range">
            <option value="daily">Daily</option>
            <option value="weekly">Weekly</option>
            <option value="monthly">Monthly</option>
            <option value="all">All time</option>
          </select>
        </div>
        <div class="closed-meta">
          <small>{{ portfolio.name }} <AutomationBadge :automation="portfolio.automation" dot-only /></small>
          <strong v-if="closedPositions?.items.length"
                  :class="{ 'positive-change': Number(closedPositions.total_gain) > 0, 'negative-change': Number(closedPositions.total_gain) < 0 }">
            {{ signedUSD.format(Number(closedPositions.total_gain)) }}
            <span v-if="closedPositions.total_gain_percent != null"> ({{ dayChange(closedPositions.total_gain_percent) }})</span>
          </strong>
        </div>
        <p v-if="closedError" role="alert">{{ closedError }}</p>
        <p v-else-if="!closedPositions">Loading closed positions…</p>
        <p v-else-if="!closedPositions.items.length">
          No closed positions {{ closedPeriod === 'daily' ? 'today' : closedPeriod === 'weekly' ? 'in the last 7 days' : closedPeriod === 'monthly' ? 'in the last 30 days' : 'yet' }}.
        </p>
        <ul v-else>
          <li v-for="item in closedPositions.items" :key="item.instrument + ':' + item.symbol">
            <div>
              <strong v-if="item.instrument==='OPTION'" :title="item.symbol">{{ contractLabel(item.symbol) }}</strong>
              <a v-else :href="'/?source=live&symbol='+encodeURIComponent(item.symbol)" target="_blank" rel="noopener">{{ item.symbol }} ↗</a>
              <small>{{ item.shares.toLocaleString('en-US') }} {{ item.instrument==='OPTION'?(item.shares===1?'contract':'contracts'):(item.shares===1?'share':'shares') }} closed</small>
            </div>
            <div class="valuation">
              <strong :class="{ 'positive-change': Number(item.gain) > 0, 'negative-change': Number(item.gain) < 0 }">
                {{ signedUSD.format(Number(item.gain)) }}
              </strong>
              <small v-if="item.gain_percent != null"
                     :class="{ 'positive-change': Number(item.gain) > 0, 'negative-change': Number(item.gain) < 0 }">
                {{ dayChange(item.gain_percent) }}
              </small>
            </div>
          </li>
        </ul>
      </section>
    </div>
  </div>
</template>
<style scoped>
.position-chart-toggle { margin-left: 6px; padding: 1px 6px; font-size: 11px; }
.position-chart-toggle[aria-pressed='true'] { border-color: var(--term-accent, #1d4ed8); color: var(--term-accent, #1d4ed8); }
.position-chart { margin-top: 10px; }
.resume-card { border-inline-start: 3px solid var(--term-accent); overflow-wrap:anywhere; }
.resume-card h2 { margin-block:0 8px; }
.resume-card p, .resume-card ul { margin-block:8px; }
.resume-card ul, .run-events { padding-inline-start:1.2rem; }
.resume-card .automation-actions { display:flex; gap:8px; flex-wrap:wrap; margin-top:12px; }
.resume-card dt { font-weight:600; }
.resume-card dd { margin:2px 0 10px; }
.run-events p { margin:3px 0 10px; }
.ticker-editor { flex:1 0 100%; min-width:0; }
.auto-horizon-card { display:grid; gap:4px; margin-bottom:12px; }
.auto-horizon-card h3 { margin:0; font-size:15px; }
#app .automation-heading .auto-label.running { background:var(--term-accent-soft); color:var(--term-accent); }
.automation-setup, .automation-decisions, .resume-card, .portfolio-grid { font-variant-numeric:tabular-nums; }
#app :is(.automation-setup, .resume-card) .primary-action { background:var(--term-accent-soft); border-color:var(--term-accent); color:var(--term-accent-hover); }
#app :is(.automation-setup, .resume-card) .primary-action:hover:enabled { background:var(--term-surface-alt); }
#app .automation-decisions :deep(.engine-insights [data-testid="run-news"] .positive-change),
#app .automation-decisions :deep(.engine-insights td:nth-child(4) .positive-change) { color:var(--term-text); }
#app .automation-decisions :deep(.engine-insights td:nth-child(4) .negative-change),
#app .automation-decisions :deep(.engine-insights td:last-child .negative-change) { color:var(--term-warn); }
#app .automation-decisions :deep(.engine-insights .chip.flatten.urgent) { color:var(--term-warn); border-color:var(--term-warn-border); }
.automation-decisions h3 { margin:0; font-size:15px; }
#app .decision-notices { padding-inline-start:1.25rem; color:var(--term-warn); }
#app .decision-notices :is(strong, span, li) { color:var(--term-warn); }
.heading-row, .overnight-row, .risk-heading { display:flex; align-items:center; gap:6px; }
.risk-heading > span { color:var(--term-text-muted); font-size:.8125rem; }
.exit-cutoff, .action-note { margin-block:4px; font-size:.8125rem; color:var(--term-text-muted); }
.overnight-toggle { display:flex; align-items:flex-start; gap:9px; padding:2px 0; cursor:pointer; }
.overnight-toggle input { width:17px; height:17px; margin-top:2px; flex:none; }
.horizon-override { font-size:12.5px; }
.override-body { display:grid; gap:10px; margin-top:10px; }
.override-mode-bar { display:flex; gap:8px; flex-wrap:wrap; }
.override-mode-bar button[aria-pressed="true"] { border-color:var(--term-accent); color:var(--term-accent); font-weight:700; }
.override-interval { display:grid; gap:4px; max-width:220px; }
.chart-links { display:flex; flex-wrap:wrap; align-items:center; gap:6px 10px; margin-top:10px; font-size:12.5px; }
.chart-links small { color:var(--term-text-muted); }
.engine-toggles { display:flex; flex-wrap:wrap; gap:14px 28px; margin-block:8px; }
.engine-toggles .toggle { display:flex; align-items:flex-start; gap:9px; flex:1 1 260px; }
.engine-toggles .toggle input { width:18px; height:18px; margin-top:2px; }
.engine-toggles .toggle small { display:block; margin-top:3px; }
.options-note { font-size:13px; }
.gate-warning-banner { margin:14px 0; padding:12px 14px; border:2px solid #dc2626; border-left-width:6px; border-radius:8px; background:#fef2f2; color:#7f1d1d; }
.gate-warning-head { font-size:14px; margin-bottom:4px; }
.gate-warning-banner p { margin:4px 0 8px; font-size:13px; color:#7f1d1d; }
.gate-failing-checks { margin:0 0 10px; padding-left:18px; font-size:13px; display:grid; gap:4px; }
.gate-confirm-label { display:flex; align-items:flex-start; gap:8px; font-size:13px; font-weight:600; cursor:pointer; }
.gate-confirm-label input { width:18px; height:18px; margin-top:2px; flex:none; }
.small-portfolio-warning { margin:12px 0; padding:12px 14px; border:1px solid var(--term-warn-border); border-left-width:4px; border-radius:var(--term-radius); background:var(--term-warn-soft); color:var(--term-warn); display:grid; gap:8px; }
#app .small-portfolio-warning :is(strong, p, label, span) { color:var(--term-warn); }
.small-warning-head { font-size:13.5px; }
.small-portfolio-warning p { margin:0; font-size:12.5px; line-height:1.45; }
.small-override-label { display:flex; align-items:flex-start; gap:8px; font-size:12.5px; font-weight:600; cursor:pointer; }
.small-override-label input { width:17px; height:17px; margin-top:2px; flex:none; }
.risk-settings { display:flex; flex-wrap:wrap; align-items:center; gap:10px; padding-block:6px; border-block:1px solid var(--term-border); }
.risk-settings label { display:grid; gap:5px; }
.risk-settings > div { flex:1 1 260px; }
.risk-settings small { display:block; margin-top:5px; }
fieldset + fieldset, .risk-settings { margin-block:8px; }
/* textarea styles live in TickerTextarea.vue */
.ticker-editor :deep(textarea) { box-sizing:border-box; width:100%; resize:vertical; font:inherit; color:inherit; background:transparent; border:1px solid var(--term-border-strong); border-radius:6px; padding:10px; }
.ticker-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
.ticker-actions button { display:inline-flex; align-items:center; gap:7px; padding:6px 12px; overflow-wrap:anywhere; }
.ticker-actions .stock-icon { width:23px; height:23px; border-radius:5px; font-size:10px; }
fieldset { border:0; padding:0; margin:0; }
input[type=number] { width:6rem; }
section { margin-bottom:18px; }
.portfolio-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(280px,30%); gap:20px; align-items:start; }
.portfolio-grid.blotter-only { grid-template-columns:minmax(0,1fr); }
.positions-column { display:grid; gap:18px; align-content:start; }
.positions-column > .panel { margin-bottom:0; }
.positions h2 { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.closed-heading { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; margin-bottom:6px; }
.closed-heading h2 { margin:0; }
.closed-heading select { width:auto; padding:5px 8px; min-height:32px; font-size:0.85rem; }
.closed-meta { display:flex; align-items:baseline; justify-content:space-between; gap:8px; flex-wrap:wrap; font-variant-numeric:tabular-nums; }
.positions ul { list-style:none; margin:12px 0 0; padding:0; }
.positions li { display:flex; justify-content:space-between; gap:12px; padding:15px 0; border-top:1px solid var(--term-border); }
.positions a { font-weight:600; }
.positions small { display:block; margin-top:4px; font-weight:400; }
.valuation { text-align:right; font-variant-numeric:tabular-nums; }
.positions-switch { margin:8px 0 4px; }
.setup-portfolio { flex:1 1 280px; }
.popout-switch { min-width:min(420px,100%); }
.all-totals { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); margin:10px 0 0; border:1px solid var(--term-border); border-radius:var(--term-radius); }
.all-totals div { padding:6px 8px; border-left:1px solid var(--term-border); }
.all-totals div:first-child { border-left:0; }
.all-totals dt { font:700 10px/1.4 var(--term-mono); letter-spacing:.06em; text-transform:uppercase; color:var(--term-text-muted); }
.all-totals dd { margin:2px 0 0; font:600 13px/1.3 var(--term-mono); }
.all-sort { display:flex; flex-wrap:wrap; align-items:center; gap:4px; margin-top:8px; font-size:12px; }
.all-sort span { margin-right:4px; color:var(--term-text-muted); }
.all-sort button { padding:3px 8px; border-radius:var(--term-radius); font-size:12px; font-weight:600; }
.all-sort button[aria-pressed="true"] { border-color:var(--term-accent); color:var(--term-accent); }
.row-book { display:inline-flex; align-items:center; gap:5px; margin-top:5px; padding:1px 6px; border:1px solid var(--term-border-strong); border-radius:2px; font-size:11.5px; color:var(--term-text-muted); max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.row-book[data-kind="webull_paper"] { border-color:#0b5cad66; }
.row-book i { font-style:normal; }
.row-book .webull-logo { width:12px; height:12px; }
.row-actions { display:inline-flex; gap:4px; margin-top:6px; }
.row-actions button { padding:2px 8px; font-size:12px; }
.positions .all-positions li { padding:12px 0; }
.automation-top-bar { display:flex; flex-wrap:wrap; align-items:flex-end; justify-content:space-between; gap:10px 14px; margin-bottom:10px; }
.automation-top-bar .setup-portfolio { flex:1 1 280px; max-width:520px; }
.automation-top-bar .mode-switcher { margin-bottom:0; }
.mode-switcher { display:flex; flex-wrap:wrap; gap:0; margin-bottom:10px; }
#app .mode-switcher button { flex:0 1 auto; min-width:0; padding:5px 16px; border:1px solid var(--term-border-strong); border-radius:0; background:var(--term-surface); color:var(--term-text-muted); font-size:13px; font-weight:600; }
#app .mode-switcher button + button { border-left-width:0; }
#app .mode-switcher button[aria-pressed="true"] { background:var(--term-accent-soft); color:var(--term-accent); box-shadow:inset 0 -2px 0 var(--term-accent); }
.mode-running-tag { font-weight:500; font-size:11.5px; opacity:.85; }
.mode-notice { margin:0 0 12px; padding:9px 12px; border:1px solid var(--term-warn-border); border-left:3px solid var(--term-warn-border); border-radius:var(--term-radius); background:var(--term-warn-soft); font-size:13px; color:var(--term-text); }
.mode-notice.guided-lock-notice { border-color:var(--term-accent); border-left-color:var(--term-accent); background:var(--term-accent-soft); }
.mode-notice a { margin-left:6px; font-weight:600; }
.engine-picker { display:flex; flex-wrap:wrap; gap:6px; margin:8px 0; }
.engine-picker button[aria-pressed="true"] { border-color:var(--term-accent); background:var(--term-accent-soft); color:var(--term-accent); font-weight:600; }
.active-engine-note { margin:4px 0 8px; font-size:12.5px; line-height:1.45; color:var(--term-text-muted); }
.experimental-options-toggle { margin-top:8px; }
.experimental-options-toggle small { font-weight:400; color:var(--term-text-muted); }
.mode-summary { display:flex; flex-wrap:wrap; gap:1px; margin:0 0 14px; border:1px solid var(--term-border); background:var(--term-border); font-variant-numeric:tabular-nums; }
.mode-summary > div { flex:1 1 130px; min-width:0; padding:6px 10px; background:var(--term-surface); overflow-wrap:anywhere; }
.mode-summary dt { font:700 10px/1.6 var(--term-mono); letter-spacing:.06em; text-transform:uppercase; color:var(--term-text-muted); }
.mode-summary dd { margin:0; font-size:13px; font-weight:600; }
.mode-summary small { display:block; font-weight:400; color:var(--term-warn); }
.mode-summary > .heat, .mode-summary > .next { flex:2 1 240px; }
.mode-summary .heat.over dd { color:var(--term-warn); }
.guided-panel table { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; font-size:13px; }
.guided-panel :is(th, td) { padding:4px 8px; border-bottom:1px solid var(--term-border); text-align:right; }
.guided-panel tr > :first-child { text-align:left; }
.legacy-frame { margin-top:8px; padding:6px 10px; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); min-width:0; }
.automation-setup[data-mode="legacy"] .legacy-frame { border-color:var(--term-warn-border); background:var(--term-warn-soft); }
.legacy-frame p { margin:0; font-size:12px; color:var(--term-text-muted); }
.legacy-frame p strong { margin-right:6px; color:var(--term-text); text-transform:uppercase; font:700 10px/1.6 var(--term-mono); letter-spacing:.06em; }
.hr-panel { margin-top:8px; padding:10px 12px; border:1px solid var(--term-warn-border); border-radius:var(--term-radius); background:var(--term-surface); display:flex; flex-direction:column; gap:10px; }
.hr-row-head { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }
.hr-label { font:700 10px/1.4 var(--term-mono); letter-spacing:.06em; text-transform:uppercase; color:var(--term-text-muted); }
.hr-tiers { margin:0; }
.performance-link { margin:-8px 0 16px; font-size:12px; color:var(--term-text-muted); }
.hr-metrics { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; font-size:12px; border-top:1px solid var(--term-border); border-bottom:1px solid var(--term-border); }
.hr-metrics th { padding:4px 6px; text-align:left; font-weight:500; color:var(--term-text-muted); border-bottom:1px solid var(--term-border); }
.hr-metrics td { padding:4px 8px; text-align:right; font-weight:600; font-family:var(--term-mono); color:var(--term-text); border-bottom:1px solid var(--term-border); }
.hr-metrics tr:last-child :is(th, td) { border-bottom:0; }
.hr-controls { display:flex; flex-wrap:wrap; gap:10px; align-items:flex-end; }
.hr-controls label { display:flex; flex-direction:column; gap:3px; font-size:12px; color:var(--term-text-muted); }
.hr-controls label.hr-0dte { flex-direction:row; align-items:center; gap:6px; padding-bottom:4px; color:var(--term-text); }
.hr-controls label.hr-0dte small { color:var(--term-text-muted); }
.hr-strat-list { display:flex; flex-direction:column; gap:4px; margin-top:4px; }
.hr-strat-item { display:flex; align-items:flex-start; gap:7px; padding:4px 6px; border:1px solid var(--term-border); border-radius:var(--term-radius); font-size:12px; cursor:pointer; }
.hr-strat-item input { margin-top:2px; }
.hr-strat-item strong { display:block; font-size:12px; color:var(--term-text); }
.hr-strat-item small { display:block; font-size:11.5px; color:var(--term-text-muted); line-height:1.35; }
.hr-select-all { font-size:11px; padding:2px 6px; }
.hr-warn { margin:4px 0 0; font-size:12px; color:var(--term-sell); font-weight:600; }
.hr-notice { margin:0; padding-top:6px; border-top:1px solid var(--term-border); font-size:11.5px; line-height:1.45; color:var(--term-text-muted); }
.hr-notice strong { color:var(--term-warn); text-transform:uppercase; font:700 10px/1.4 var(--term-mono); letter-spacing:.05em; }
.drawer-section { margin:10px 0 0; font-size:13px; }
.drawer-section h4 { margin:0 0 4px; font-size:13px; }
.drawer-section p { margin:4px 0; color:var(--term-text-muted); }
@media (max-width:420px) {
  #app .mode-switcher button { flex:1 1 auto; padding-inline:8px; }
}
@media(max-width:850px) {
  .portfolio-grid { grid-template-columns:minmax(0,1fr); gap:12px; }
  .positions-column { grid-row:1; }
}
</style>
<style scoped>
/* Light theme keeps the fixed banner colors the workstation check reads; dark gets its own. */
[data-theme=dark] #app .gate-warning-banner { border-color:var(--term-sell); background:var(--term-sell-soft); color:var(--term-text); }
[data-theme=dark] #app .gate-warning-banner p { color:var(--term-text); }
[data-theme=dark] #app .row-book, [data-theme=dark] #app .all-sort span, [data-theme=dark] #app .all-totals dt { color: var(--term-text-muted); }
[data-theme=dark] #app .all-sort button[aria-pressed="true"] { border-color: var(--term-accent); color: var(--term-accent-hover); }
</style>
