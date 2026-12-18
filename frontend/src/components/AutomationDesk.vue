<script setup>
import { contractLabel } from '../contractLabel'
import { dayChange } from '../portfolioFormatting'
import { computed, ref, watch, onMounted, onBeforeUnmount } from 'vue'
import { postJson, requestJson, patchJson } from '../api'
import PaperAccount from './PaperAccount.vue'
import StockIcon from './StockIcon.vue'
import AutomationAdvanced from './AutomationAdvanced.vue'
import AutomationInsights from './AutomationInsights.vue'
import SchwabStatus from './SchwabStatus.vue'
import HorizonPicker from './HorizonPicker.vue'
import TickerTextarea from './TickerTextarea.vue'
import Recommendations from './Recommendations.vue'
import {
  AUTOMATION_INTERVALS, BUILTIN_MODES, COMBINED_PREFIX, buildRiskOverrides, buildStartPayload,
  formatSignalParams, normalizeAutomationInterval, normalizeAutomationOptions, normalizeNewsMode,
  resolveStrategyChoice, riskLevelHelp,
} from '../automationOptions'
import {
  DEFAULT_HORIZON,
  applyRecommendationToSelection,
  createLatestRequestController,
  evaluateStartGate,
  fetchRecommendations,
  formatExitProfile,
  formatParams,
  getHorizon,
  horizonForInterval,
  normalizeHorizon,
  normalizeStrategyAlias,
  pollRecommendationJob,
  triggerRecommendationsRefresh,
  unavailableRecommendations,
} from '../horizons'
import { parseAutomationPlanParams } from '../analyzer'
import { openPopoutWindow, routeHref } from '../routes'
import PortfolioSwitcher from './PortfolioSwitcher.vue'
import { ALL_PORTFOLIOS, aggregatePositions, readPositionsScope, sortPositionRows, writePositionsScope } from '../accounts.js'
const props=defineProps({profile:Object,portfolio:Object,portfolios:Array,section:{type:String,default:''},
  // Onboarding defaults: preselect a horizon before the user chooses; show the preferred risk as a hint only.
  preferredHorizon:{type:String,default:null},preferredRiskPercent:{type:Number,default:null}})
// A pop-out window shows one section; the full desk shows all of them with pop-out buttons.
const shows = name => !props.section || props.section === name
const POPOUT_SIZES = { setup: { width: 1180, height: 860 }, decisions: { width: 1000, height: 640 }, positions: { width: 1180, height: 820 }, blotter: { width: 1100, height: 820 } }
function popOut(panel) { openPopoutWindow(routeHref('automation', { panel }), 'automation-' + panel, POPOUT_SIZES[panel]) }
const emit=defineEmits(['select','changed'])
const initialPlan = parseAutomationPlanParams(location.search)
const tickers=ref(initialPlan.symbol || new URLSearchParams(location.search).get('symbol') || 'SPY')
const symbols=computed(()=>[...new Set(tickers.value.toUpperCase().split(/[\s,;]+/).filter(Boolean))])
const invalid=computed(()=>symbols.value.filter(s=>!/^[A-Z][A-Z0-9.-]{0,15}$/.test(s)))
function append(items) { tickers.value=[...new Set([...symbols.value,...items])].join(', ') }
function addList(event) {
  const list=lists.value.find(l=>l.id===event.target.value)
  if(list) append(list.rows.map(r=>r.symbol))
  event.target.value=''
}
const strategies = BUILTIN_MODES
const planned = Boolean(initialPlan.horizon || initialPlan.interval)
const startHorizon = !planned && props.preferredHorizon ? props.preferredHorizon : null
const initialInterval = initialPlan.interval || (startHorizon ? getHorizon(startHorizon).defaultInterval : '1m')
const horizon = ref(initialPlan.horizon || startHorizon || horizonForInterval(initialInterval) || DEFAULT_HORIZON)
let horizonTouched = planned
let pendingPlanRiskPct = initialPlan.riskPct
const recommendations = ref(unavailableRecommendations(DEFAULT_HORIZON))
const recommendationsBySymbol = ref({})
const recommendationsKnownAvailable = ref(false)
const recommendationsLoading = ref(false)
const recommendationsRefreshing = ref(false)
const recommendationsRefreshError = ref('')
const selectedRecommendation = ref(null)
const selectedParams = ref({})
const selectedExitProfile = ref({})
const gateAcknowledged = ref(false)
const validSymbols = computed(() => symbols.value.filter(s => !invalid.value.includes(s)))
const validSymbolsKey = computed(() => validSymbols.value.join(','))
const primarySymbol = computed(() => symbols.value[0] || '')
const combinedChoices = computed(() => {
  const base = engineOptions.value.combined
  if (!combined.value || base.some(s => s.name === combined.value)) return base
  return [...base, { id: COMBINED_PREFIX + combined.value, name: combined.value, label: combined.value, description: 'Recommended strategy from scorecard.', kind: 'combined' }]
})
const signalChoices = computed(() => combinedChoices.value.filter(s => s.kind === 'signal'))
const multiSignalChoices = computed(() => combinedChoices.value.filter(s => s.kind !== 'signal'))
const intervalChoices = computed(() => {
  const base = AUTOMATION_INTERVALS.filter(item => engineOptions.value.intervals.includes(item.value))
  if (horizon.value === 'swing' || interval.value === '1d' || engineOptions.value.intervals.includes('1d')) {
    return [...base, { value: '1d', label: '1 day' }]
  }
  return base
})
const mode=ref('sma'), interval=ref(initialInterval), short=ref(2), long=ref(3), lists=ref([]), state=ref(null)
// Wave 2 engine settings. The backend evaluates signals, gates, sizing and exits; the page only sends choices.
const engineOptions=ref(normalizeAutomationOptions(null)), optionsError=ref('')
// News is decided automatically by the backend (auto). "off" is an override inside Advanced settings only.
const combined=ref(''), newsMode=ref('auto'), supervisor=ref(false), chartImage=ref(false), riskValues=ref({})
let newsModeTouched=false
function setNewsMode(value){ newsMode.value=normalizeNewsMode(value); newsModeTouched=true }
const choice=computed({
  get:()=>combined.value?COMBINED_PREFIX+combined.value:mode.value,
  set:value=>{
    const next=resolveStrategyChoice(value)
    mode.value=next.mode
    combined.value=next.strategy||''
    short.value=mode.value==='ema'?9:2
    long.value=mode.value==='ema'?21:3
    gateAcknowledged.value=false
    if (selectedRecommendation.value && normalizeStrategyAlias(selectedRecommendation.value.strategy) !== normalizeStrategyAlias(combined.value || mode.value)) {
      selectedRecommendation.value = null
      selectedParams.value = {}
      selectedExitProfile.value = {}
    }
  },
})
const appliedConfigSummary = computed(() => {
  const parts = []
  const exitText = formatExitProfile(selectedExitProfile.value)
  const runParams = state.value?.run?.params
  const params = selectedRecommendation.value ? selectedParams.value : runParams
  const strategy = selectedRecommendation.value?.strategy || state.value?.run?.strategy_name || combined.value || mode.value
  const paramsText = formatSignalParams(strategy, params) || formatParams(params)
  if (exitText) parts.push(`Exit profile: ${exitText}`)
  if (paramsText) parts.push(`Signal params: ${paramsText}`)
  return parts.join(' · ')
})
const startGate = computed(() => evaluateStartGate({
  loading: recommendationsLoading.value,
  recommendations: recommendations.value,
  recommendationsBySymbol: recommendationsBySymbol.value,
  endpointAvailable: recommendationsKnownAvailable.value,
  selectedItem: selectedRecommendation.value,
  mode: mode.value,
  combined: combined.value,
  symbol: primarySymbol.value,
  symbols: validSymbols.value,
  interval: interval.value,
  horizon: horizon.value,
  acknowledged: gateAcknowledged.value,
}))
const recReadTracker = createLatestRequestController(flag => { recommendationsLoading.value = flag })
const recRefreshTracker = createLatestRequestController(flag => { recommendationsRefreshing.value = flag })
async function loadRecommendations() {
  const controller = recReadTracker.begin()
  const targetHorizon = horizon.value
  const targetSymbols = validSymbols.value.length ? [...validSymbols.value] : ['']
  try {
    const fetched = await Promise.all(
      targetSymbols.map(sym =>
        fetchRecommendations(
          { horizon: targetHorizon, symbol: sym },
          globalThis.fetch,
          { signal: controller.signal },
        ).then(payload => [sym, payload]),
      ),
    )
    if (!recReadTracker.isCurrent(controller)) return
    const bySym = {}
    let anyAvailable = false
    for (const [sym, payload] of fetched) {
      if (sym) bySym[sym] = payload
      if (payload.available) anyAvailable = true
    }
    recommendationsBySymbol.value = bySym
    recommendations.value = fetched[0]?.[1] ?? unavailableRecommendations(targetHorizon)
    if (anyAvailable) recommendationsKnownAvailable.value = true
  } catch (e) {
    if (e?.name !== 'AbortError' && recReadTracker.isCurrent(controller)) {
      recommendationsBySymbol.value = {}
      recommendations.value = unavailableRecommendations(targetHorizon)
    }
  } finally {
    recReadTracker.finish(controller)
  }
}
function onGateSaved() {
  gateAcknowledged.value = false
  loadRecommendations()
}
async function refreshRecommendations() {
  if (recommendationsRefreshing.value) return
  const controller = recRefreshTracker.begin()
  recommendationsRefreshError.value = ''
  try {
    const started = await triggerRecommendationsRefresh(
      { horizon: horizon.value, symbol: primarySymbol.value },
      globalThis.fetch,
      { signal: controller.signal },
    )
    if (!recRefreshTracker.isCurrent(controller)) return
    if (!started.ok) {
      if (started.unavailable) {
        recommendations.value = unavailableRecommendations(horizon.value, started.error)
      } else {
        recommendationsRefreshError.value = started.error
      }
      return
    }
    await pollRecommendationJob(started.jobId, globalThis.fetch, { signal: controller.signal })
    if (recRefreshTracker.isCurrent(controller)) {
      await loadRecommendations()
    }
  } catch (e) {
    if (e?.name !== 'AbortError' && recRefreshTracker.isCurrent(controller)) {
      recommendationsRefreshError.value = e.message || 'Could not refresh recommendations.'
    }
  } finally {
    recRefreshTracker.finish(controller)
  }
}
function pickHorizon(nextHorizon) {
  horizonTouched = true
  onHorizonChange(nextHorizon)
}
// Preferences load after the desk; apply the account's default horizon once if the user has not chosen yet.
watch(() => props.preferredHorizon, value => {
  if (value && !horizonTouched && !active.value && !busy.value) onHorizonChange(value)
})
function onHorizonChange(nextHorizon) {
  const normalized = normalizeHorizon(nextHorizon)
  if (normalized === horizon.value) return
  horizon.value = normalized
  interval.value = getHorizon(normalized).defaultInterval
  selectedRecommendation.value = null
  selectedParams.value = {}
  selectedExitProfile.value = {}
  gateAcknowledged.value = false
}
function selectRecommendation(item) {
  const applied = applyRecommendationToSelection(item, engineOptions.value.riskDefaults)
  horizon.value = applied.horizon
  mode.value = applied.mode
  combined.value = applied.combined
  short.value = applied.short
  long.value = applied.long
  interval.value = applied.interval
  selectedParams.value = applied.params
  selectedExitProfile.value = applied.exitProfile
  if (Object.keys(applied.riskUpdates).length) {
    riskValues.value = { ...riskValues.value, ...applied.riskUpdates }
  }
  selectedRecommendation.value = item
  gateAcknowledged.value = false
}
function clearAppliedConfig() {
  selectedRecommendation.value = null
  selectedParams.value = {}
  selectedExitProfile.value = {}
  gateAcknowledged.value = false
}
// A run's horizon and candle interval must agree (the backend rejects a mismatch), so the interval leads.
watch(interval, value => {
  const matching = horizonForInterval(value)
  if (matching && matching !== horizon.value) {
    horizon.value = matching
    clearAppliedConfig()
    return
  }
  if (
    (selectedRecommendation.value || Object.keys(selectedExitProfile.value).length || Object.keys(selectedParams.value).length) &&
    selectedRecommendation.value?.interval?.toLowerCase() !== String(value || '').toLowerCase()
  ) {
    clearAppliedConfig()
  }
})
watch(primarySymbol, (next, prev) => {
  if (prev && next !== prev) {
    clearAppliedConfig()
  }
})
watch([horizon, validSymbolsKey], () => {
  gateAcknowledged.value = false
  loadRecommendations()
}, { immediate: true })
watch([interval, short, long], () => {
  gateAcknowledged.value = false
})
const strategyHelp=computed(()=>combined.value
  ? (engineOptions.value.combined.find(s=>s.name===combined.value)?.description||'Server-side combined signal.')+' Evaluated deterministically by the backend engine.'
  : strategies.find(s=>s.id===mode.value)?.help||engineOptions.value.modeHelp[mode.value]||'')
const riskCheck=computed(()=>buildRiskOverrides(riskValues.value,engineOptions.value.riskDefaults))
const riskInvalid=computed(()=>Object.keys(riskCheck.value.errors).length>0)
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
    if(combined.value&&!next.combined.some(s=>s.name===combined.value))choice.value='sma'
  } catch(e) { optionsError.value='Engine options unavailable. Combined strategies and advanced thresholds are hidden. '+e.message }
}
const error=ref(''), busy=ref(false)
const active=computed(()=>!!state.value?.run.enabled)
const options=ref(false), previous=ref(null)
const holdings=computed(()=>{
  const grouped=new Map()
  for(const p of props.portfolio.positions){
    const option=p.instrument==='OPTION'
    const symbol=option?p.symbol.replace(/\s*\d{6}[CP]\d{8}$/,''):p.symbol
    if(!grouped.has(symbol))grouped.set(symbol,[])
    grouped.get(symbol).push(option?p.shares+' × '+contractLabel(p.symbol):p.shares+' shares')
  }
  return grouped
})
watch(()=>props.portfolio.id,async book=>{
  previous.value=null
  try {
    const saved=await requestJson('/api/paper/automation/settings/'+encodeURIComponent(book))
    if(book===props.portfolio.id)previous.value=saved
  } catch(e){if(book===props.portfolio.id)error.value=e.message}
},{immediate:true})
function restore(){
  const saved=previous.value
  clearAppliedConfig()
  tickers.value=saved.symbols.join(', ')
  mode.value=saved.mode
  if(saved.horizon)horizon.value=normalizeHorizon(saved.horizon)
  if(saved.interval){
    interval.value=saved.interval==='1d'?'1d':normalizeAutomationInterval(saved.interval)
    if(!saved.horizon){
      const matched=horizonForInterval(interval.value)
      if(matched)horizon.value=matched
    }
  }
  short.value=saved.short
  long.value=saved.long
  options.value=saved.mixed?'both':saved.options
  combined.value=saved.strategy&&engineOptions.value.combined.some(s=>s.name===saved.strategy)?saved.strategy:''
  if(combined.value)mode.value='sma'
  if(saved.news_mode||typeof saved.ignore_news==='boolean'){newsMode.value=normalizeNewsMode(saved.news_mode,saved.ignore_news);newsModeTouched=true}
  if(typeof saved.supervisor==='boolean')supervisor.value=saved.supervisor
  if(typeof saved.chart_image==='boolean')chartImage.value=saved.chart_image
  if(saved.risk_overrides&&typeof saved.risk_overrides==='object')riskValues.value={...engineOptions.value.riskDefaults,...saved.risk_overrides}
  gateAcknowledged.value=false
}
watch(()=>props.portfolio.id,()=>{options.value=false},{immediate:true})
const savingRisk=ref(false)
const riskHelp=computed(()=>riskLevelHelp(props.portfolio.risk_level,{options:mode.value==='openai'&&options.value===true,riskPctByLevel:engineOptions.value.riskPctByLevel}))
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
let timer, disposed=false
function current(id) { return !disposed && state.value?.run.id===id }
function stopPolling() { clearInterval(timer); timer=undefined }
async function refresh(id) {
  try {
    const next=await requestJson(base+id)
    if (!current(id)) return
    const wasRunning=active.value
    state.value=next
    if (!next.run.enabled) { stopPolling(); if(wasRunning) emit('changed') }
  } catch(e) { if(current(id)) error.value=e.message }
}
function observe(next) {
  stopPolling()
  state.value=next
  if (next?.run.enabled) {
    const id=next.run.id
    timer=setInterval(()=>refresh(id),2500)
  }
}
async function attach(book) {
  if (state.value && state.value.run.book!==book) { stopPolling(); state.value=null }
  try {
    const running=await requestJson(base+'active/'+encodeURIComponent(book))
    if (!disposed && book===props.portfolio.id && running && !active.value) observe(running)
  } catch(e) { if(book===props.portfolio.id) error.value=e.message }
}
watch(()=>props.portfolio.id,attach,{immediate:true})
async function start() {
  busy.value=true
  error.value=''
  try {
    const riskOverrides=riskCheck.value.overrides
    const runInterval=interval.value==='1d'?'1d':normalizeAutomationInterval(interval.value)
    const sendChartImage=mode.value==='openai'&&chartImage.value===true
    const result=await postJson(base+'start',buildStartPayload({symbol:symbols.value[0],symbols:symbols.value,
      webull_paper:!!props.portfolio.webull,options:mode.value==="openai"&&!!options.value,mixed:mode.value==="openai"&&options.value==="both",mode:mode.value,short:short.value,long:long.value,interval:runInterval,book:props.portfolio.id},
      {strategy:combined.value||null,newsMode:newsMode.value,supervisor:supervisor.value,chartImage:sendChartImage,interval:runInterval,riskOverrides,
        horizon:horizon.value,gateAcknowledged:startGate.value.gateAcknowledgedForPayload,exitProfile:selectedExitProfile.value,
        params:selectedRecommendation.value?selectedParams.value:undefined}))
    previous.value={symbols:[...symbols.value],mode:mode.value,horizon:horizon.value,interval:runInterval,short:short.value,long:long.value,options:!!options.value,mixed:options.value==='both',
      strategy:combined.value||null,params:selectedRecommendation.value?{...selectedParams.value}:undefined,
      news_mode:newsMode.value,ignore_news:newsMode.value==='off',supervisor:supervisor.value,chart_image:sendChartImage,risk_overrides:{...riskOverrides}}
    if(disposed) return
    observe(result)
    emit('changed')
  } catch(e) { error.value=e.message } finally { busy.value=false }
}
function switchPortfolio(id) {
  if (id === props.portfolio.id) return
  observe(null)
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
const more=ref(false), result=ref('')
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
watch(()=>props.portfolio.id,()=>{result.value='';more.value=false;closedPositions.value=null})
watch([()=>props.portfolio.id,closedPeriod,()=>props.portfolio.cash,()=>props.portfolio.gain_loss],loadClosed,{immediate:true})
async function liquidate(){
  const book=props.portfolio
  const url='/api/paper/'+book.id+'/ai-close'
  busy.value=true
  result.value=''
  try {
    const orders=await requestJson(url)
    if(book.id!==props.portfolio.id)return
    if(!orders.length){result.value='No remaining local OpenAI purchases.';return}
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
  busy.value=true
  try {
    observe(await postJson(base+state.value.run.id+'/stop',{}))
    emit('changed')
  } catch(e) { error.value='Stop unconfirmed. '+e.message } finally { busy.value=false }
}
onMounted(async()=>{
  loadEngineOptions()
  try { lists.value=await requestJson('/api/profiles/'+props.profile.id+'/watchlists') }
  catch(e) { error.value=e.message }
})
// Leaving the page does not stop a run: the backend keeps trading until Stop.
onBeforeUnmount(()=>{closedRead?.abort();recReadTracker.abort();recRefreshTracker.abort();disposed=true;stopPolling()})
</script>
<template>
  <div v-if="!section" class="page-heading"><div><span class="eyebrow">Simulation · Regular session</span><h1>Paper Trade automation</h1>
    <p>The backend runs automation on each completed candle for the selected interval, sharing the portfolio cash. Closing this page does not stop it.</p></div>
    <strong role="status" class="auto-label" :class="{running: active || portfolio.automated_symbols?.length}">
      (AUTO TRADING) · {{ active ? 'Running' : portfolio.automated_symbols?.length ? 'Running in another view' : 'Stopped' }}
    </strong></div>
  <SchwabStatus v-if="!section" mode="compact"/>
  <div v-if="section" class="popout-titlebar"><strong>{{ { setup: 'Automation setup', decisions: 'Latest decisions', positions: 'Account & positions', blotter: 'Portfolio blotter' }[section] }}</strong>
    <PortfolioSwitcher v-if="section !== 'positions'" class="popout-switch" compact hide-label label="Pop-out portfolio" :portfolios="portfolios"
                       :model-value="portfolio.id" :disabled="active || busy" @change="switchPortfolio" />
    <span role="status" class="auto-label" :class="{running: active || portfolio.automated_symbols?.length}">(AUTO TRADING) · {{ active ? 'Running' : portfolio.automated_symbols?.length ? 'Running' : 'Stopped' }}</span></div>
  <section v-if="shows('setup')" class="panel tool-panel automation-setup has-popout">
    <button v-if="!section" type="button" class="quiet popout-button section-popout" aria-label="Pop out automation setup" title="Pop out automation setup" @click="popOut('setup')">↗</button>
    <div class="setup-col setup-config">
    <HorizonPicker :model-value="horizon" :disabled="active || busy || savingRisk" @update:model-value="pickHorizon" />
    <fieldset :disabled="active || busy || savingRisk" class="tool-form">
      <PortfolioSwitcher class="setup-portfolio" :portfolios="portfolios" :model-value="portfolio.id" :disabled="active || busy || savingRisk"
                         @change="switchPortfolio" />
      <label>Strategy<select v-model="choice" data-testid="automation-strategy">
        <option v-for="s in strategies" :key="s.id" :value="s.id">{{ s.name }}</option>
        <optgroup v-if="signalChoices.length" label="Specialized signals · server engine">
          <option v-for="s in signalChoices" :key="s.id" :value="s.id">{{ s.label }}</option>
        </optgroup>
        <optgroup v-if="multiSignalChoices.length" label="Combined signals · server engine">
          <option v-for="s in multiSignalChoices" :key="s.id" :value="s.id">{{ s.label }}</option>
        </optgroup></select></label>
      <label>Candle interval<select v-model="interval" data-testid="automation-interval">
        <option v-for="item in intervalChoices" :key="item.value" :value="item.value">{{ item.label }}</option>
      </select></label>
      <label v-if="!combined && !['rsi','macd'].includes(mode)">Short {{ mode==='ema' ? 'EMA' : 'SMA' }}<input type="number" min="1" v-model.number="short"></label>
      <label v-if="!combined && !['rsi','macd'].includes(mode)">Long {{ mode==='ema' ? 'EMA' : 'SMA' }}<input type="number" min="2" v-model.number="long"></label>
    </fieldset>
    <p v-if="appliedConfigSummary" class="applied-config" data-testid="applied-recommendation-config">
      <span><strong>Applied scorecard config:</strong> {{ appliedConfigSummary }}</span>
      <button type="button" class="quiet" :disabled="active || busy" @click="clearAppliedConfig">Clear</button>
    </p>
    <Recommendations
      :horizon="horizon"
      :symbol="primarySymbol"
      :recommendations="recommendations"
      :loading="recommendationsLoading"
      :refreshing="recommendationsRefreshing"
      :refresh-error="recommendationsRefreshError"
      :selected-id="selectedRecommendation?.id || ''"
      :disabled="active || busy || savingRisk"
      @select="selectRecommendation"
      @refresh="refreshRecommendations"
    />
    <fieldset :disabled="active || busy" class="tool-form engine-toggles">
      <label class="toggle"><input type="checkbox" v-model="supervisor" data-testid="automation-supervisor">
        <span>AI supervisor<small>{{ supervisor ? 'Adds asynchronous regime, strategy and catalyst review. It never sits in the order path. May make paid model calls.' : 'Off. No supervisor model calls.' }}</small></span></label>
      <label v-if="mode==='openai'" class="toggle" data-testid="automation-chart-image">
        <input type="checkbox" v-model="chartImage">
        <span>Chart image to OpenAI<small>{{ chartImage ? 'On. Renders a server-side chart PNG when drawn evidence matches frozen facts. Adds image token cost.' : 'Off (default). Sends structured frozen facts only to avoid extra image token cost.' }}</small></span>
      </label>
    </fieldset>
    <p v-if="optionsError" class="options-note">{{ optionsError }}</p>
    <AutomationAdvanced v-model="riskValues" :news-mode="newsMode" :news-available="engineOptions.newsAvailable" @update:news-mode="setNewsMode" @gate-saved="onGateSaved" :defaults="engineOptions.riskDefaults" :loaded="engineOptions.loaded && Object.keys(engineOptions.riskDefaults).length>0" :disabled="active || busy"/>
    <div class="risk-settings">
      <label>Risk per entry<select data-testid="automation-risk-level" :value="portfolio.risk_level" :disabled="savingRisk || busy" @change="setRisk">
        <option value="conservative">Conservative</option><option value="balanced">Balanced</option>
        <option value="aggressive">Aggressive</option>
      </select></label>
      <label v-if="mode==='openai'">Trade instrument<select v-model="options" :disabled="active||busy">
        <option :value="false">Shares</option><option :value="true">Options</option><option value="both">Shares + options</option>
      </select></label>
      <div data-testid="automation-risk-help">{{ riskHelp }}
        <small v-if="preferredRiskPercent != null" data-testid="preferred-risk-hint">Your account preference: {{ preferredRiskPercent }}% per trade. Not applied automatically; adjust Risk per trade in Advanced settings to use it.</small>
        <small>Saved for {{ portfolio.name }}. Applies to future entries, including during a run. Existing orders stay unchanged. Exits close the managed position; an AI reduce sells a fraction of it. Crossover, review and balance checks still apply.</small>
      </div>
    </div>
    <p v-if="mode==='openai'&&options==='both'">The AI compares shares and long options. It can submit one checked order per ticker per candle or skip. Risk sizing applies to both.</p>
    <p v-if="mode==='openai'&&options">Long options only. An up cross can open a call and a down cross can open a put. An opposite signal exits first. The agent reviews a near-money contract beyond today. Each contract represents 100 shares. Contract counts come from the risk level, the premium stop and the position cap, not a fixed count. Sandbox quotes may be delayed. Close local positions before expiry.</p>
    <p v-if="portfolio.webull"><b>Webull PaperTrade</b> · Stock strategies use the same server-side signal, quote, sizing and exit checks as local paper runs, then send DAY limits to the sandbox. Options still require OpenAI review. Stop leaves submitted orders at Webull. Manage them there. Last sync {{new Date(portfolio.synced).toLocaleString()}}.</p>
    </div>
    <div class="setup-col setup-run">
    <fieldset :disabled="active || busy || savingRisk" class="tool-form">
      <div class="ticker-editor">
        <label>Tickers · {{ symbols.length }} / 30
          <TickerTextarea v-model="tickers" :rows="2" placeholder="Type a company or ticker, e.g. Apple or SPY" describedby="ticker-help" :disabled="active || busy || savingRisk"/>
        </label>
        <small id="ticker-help">Type a company or ticker and press Tab to add the suggestion, or paste tickers separated by commas, spaces or new lines. Duplicates count once.</small>
        <div class="ticker-actions">
          <select v-if="lists.length" aria-label="Add watchlist" @change="addList">
            <option value="">Add watchlist</option><option v-for="l in lists" :key="l.id" :value="l.id">{{ l.name }}</option>
          </select>
          <button v-if="portfolio.positions.length" @click="append([...holdings.keys()])">Add portfolio holdings</button>
          <button :disabled="!symbols.length" @click="tickers=''">Clear all</button>
        </div>
        <div v-if="!active" class="ticker-actions">
          <button v-for="s in symbols" :key="s" :aria-label="'Remove '+s" @click="tickers=symbols.filter(t=>t!==s).join(', ')">
            <StockIcon v-if="!invalid.includes(s)" :symbol="s"/>{{ s }} ×
          </button>
        </div>
        <small v-for="s in symbols.filter(t=>holdings.has(t))" :key="'held-'+s" style="display:block">{{s}} · {{holdings.get(s).join(' · ')}}</small>
        <p v-if="invalid.length" role="alert">Check these tickers — {{ invalid.join(', ') }}</p>
        <p v-if="symbols.length>30" role="alert">Remove {{ symbols.length-30 }} to stay within 30 tickers.</p>
      </div>
    </fieldset>
    <small>⭐ Recommended for getting started · ✦ Uses OpenAI</small>
    <p>{{ strategyHelp }}</p>
    <p v-if="mode==='openai'">Up to two paid model calls per symbol per completed minute use your backend API key. With automatic news, recent headlines add one short relevance check per symbol at most every 15 minutes. Stop to end new requests.</p>
    <p v-else>No model calls. Entries are risk-sized from portfolio equity. A sell signal closes the position the engine manages for that ticker, or the shares held when nothing is managed.</p>
    <p v-if="!portfolio.webull && !(mode==='openai' && options)">Orders wait for a later eligible trade. Starting replaces any active run for this portfolio. Stopping cancels its pending automated orders.</p>
    <p v-if="mode==='openai'">On restart, the AI reviews the last outcome and available intervening candles for each ticker. Missed signals are never replayed.</p>
    <div v-if="startGate.showFailingBanner" class="gate-warning-banner" data-testid="failing-strategy-banner">
      <div id="start-gate-warning" role="alert">
        <div class="gate-warning-head">
          <strong><span aria-hidden="true">⚠</span> {{ startGate.bannerTitle }}</strong>
        </div>
        <p>{{ startGate.bannerReason }}</p>
        <ul v-if="startGate.failingChecks.length" class="gate-failing-checks" aria-label="Failing validation checks">
          <li v-for="check in startGate.failingChecks" :key="check.symbol ? `${check.symbol}:${check.name}` : check.name">
            <span aria-hidden="true">✗</span> <strong>Fail</strong><template v-if="check.symbol"> · {{ check.symbol }}</template> · {{ check.label }}: <span class="numeric">{{ check.valueText }}</span> (bar {{ check.thresholdText }})
          </li>
        </ul>
      </div>
      <label class="gate-confirm-label">
        <input type="checkbox" v-model="gateAcknowledged" :disabled="active || busy" data-testid="gate-acknowledge-checkbox">
        <span>I understand this strategy did not pass the validation bar and want to start paper automation anyway.</span>
      </label>
    </div>
    <p v-else-if="!startGate.canStart && startGate.bannerReason" id="start-gate-warning" class="options-note" role="status">{{ startGate.bannerReason }}</p>
    <div class="automation-actions">
    <button v-if="previous&&!active" :disabled="busy" @click="restore">Restore last settings</button>
    <button class="primary-action" :disabled="active || busy || savingRisk || !symbols.length || symbols.length>30 || invalid.length || short<1 || long<=short || riskInvalid || !startGate.canStart" :aria-describedby="!startGate.canStart && startGate.bannerReason ? 'start-gate-warning' : undefined" @click="start">{{portfolio.webull?'Start Webull paper automation':'Start automation'}}</button>
    <button :disabled="!active || busy" @click="stop">Stop automation</button>
    <button v-if="!portfolio.webull" :disabled="busy" @click="liquidate">Liquidate AI positions…</button>
    <small v-else>Close Webull positions individually. Broker history may omit manual trades.</small>
    </div>
    <p role="status" v-if="result">{{result}}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-for="s in symbols" :key="s"><a target="_blank" rel="noopener" :href="'/?source=live&session=RTH&symbol='+encodeURIComponent(s)">{{ s }} ↗</a></p>
    </div>
  </section>
  <p v-if="section === 'decisions' && !state" class="panel tool-panel" role="status">No automation run is being observed for {{ portfolio.name }}. Decisions appear here once a run starts.</p>
  <section v-if="state && shows('decisions')" class="panel tool-panel has-popout">
    <button v-if="!section" type="button" class="quiet popout-button section-popout" aria-label="Pop out latest decisions" title="Pop out latest decisions" @click="popOut('decisions')">↗</button><details open><summary><strong>Latest decisions · {{ String(state.run.strategy||mode).split('-')[0].toUpperCase() }}</strong></summary>
    <AutomationInsights :state="state" :symbols="state.run.symbols ?? symbols"/>
    <p>{{ portfolio.name }} · Available cash {{ Number(state.account.cash).toLocaleString('en-US',{style:'currency',currency:'USD'}) }}</p>
    <p v-if="!state.jobs.length">Waiting for a newly completed candle.</p>
    <div class="table-scroll"><table><thead><tr><th>Candle UTC</th><th>Stock</th><th>Signal</th><th>Decision</th><th>Outcome</th></tr></thead>
      <tbody><tr v-for="j in (more ? state.jobs : state.jobs.slice(0,5))" :key="j.id"><td>{{ j.candle }}</td><td>{{ j.symbol }}</td><td>{{ j.crossover || '—' }}</td>
        <td>{{ j.proposal || j.action || '—' }} {{ j.verdict }}<span v-if="j.capture?.source === 'server'" class="capture-badge">Server chart</span><details v-if="j.handoff"><summary>Restart handoff</summary>
          Last cutoff {{j.handoff.last_cutoff}} · {{j.handoff.status}} · {{j.handoff.outcome}}
          <p>{{j.handoff.observed_minutes}} recorded minutes across {{j.handoff.elapsed_minutes}} elapsed · {{j.handoff.crossover_count}} crossovers
          <span v-if="j.handoff.change_percent!=null"> · {{j.handoff.change_percent}}%</span></p>{{j.handoff.coverage}}
        </details><details v-if="j.explanation"><summary>Evidence</summary>{{ j.explanation }}</details></td>
        <td>{{ j.status }} · {{ j.fill_price || j.reason }}</td></tr></tbody></table></div>
    <button v-if="state.jobs.length>5" :aria-expanded="more" @click="more=!more">{{more?'Show less':'Show more ('+(state.jobs.length-5)+')'}}</button></details>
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
            <div><dt>Books</dt><dd>{{ allPositions.totals.portfolios }} / {{ portfolios.length }}</dd></div>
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
          <small>{{ portfolio.name }}</small>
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
.ticker-editor { flex:1 0 100%; min-width:0; }
.engine-toggles { display:flex; flex-wrap:wrap; gap:14px 28px; margin-block:14px; }
.engine-toggles .toggle { display:flex; align-items:flex-start; gap:9px; flex:1 1 260px; }
.engine-toggles .toggle input { width:18px; height:18px; margin-top:2px; }
.engine-toggles .toggle small { display:block; margin-top:3px; }
.options-note { font-size:13px; }
.applied-config { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; margin:10px 0 0; padding:8px 12px; border:1px solid #bfd3c6; border-radius:6px; background:#eef6f1; font-size:13px; }
.gate-warning-banner { margin:14px 0; padding:12px 14px; border:2px solid #dc2626; border-left-width:6px; border-radius:8px; background:#fef2f2; color:#7f1d1d; }
.gate-warning-head { font-size:14px; margin-bottom:4px; }
.gate-warning-banner p { margin:4px 0 8px; font-size:13px; color:#7f1d1d; }
.gate-failing-checks { margin:0 0 10px; padding-left:18px; font-size:13px; display:grid; gap:4px; }
.gate-confirm-label { display:flex; align-items:flex-start; gap:8px; font-size:13px; font-weight:600; cursor:pointer; }
.gate-confirm-label input { width:18px; height:18px; margin-top:2px; flex:none; }
.risk-settings { display:flex; flex-wrap:wrap; align-items:center; gap:16px; padding:14px; background:#65897615; border-radius:8px; }
.risk-settings label { display:grid; gap:5px; }
.risk-settings div { flex:1 1 260px; }
.risk-settings small { display:block; margin-top:5px; }
fieldset + fieldset, .risk-settings { margin-block:14px; }
/* textarea styles live in TickerTextarea.vue */
.ticker-editor :deep(textarea) { box-sizing:border-box; width:100%; resize:vertical; font:inherit; color:inherit; background:transparent; border:1px solid #82988c; border-radius:6px; padding:10px; }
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
.positions li { display:flex; justify-content:space-between; gap:12px; padding:15px 0; border-top:1px solid #84958a55; }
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
@media(max-width:850px) {
  .portfolio-grid { grid-template-columns:minmax(0,1fr); gap:12px; }
  .positions-column { grid-row:1; }
}
</style>
<style scoped>
[data-theme=dark] #app .row-book, [data-theme=dark] #app .all-sort span, [data-theme=dark] #app .all-totals dt { color: var(--term-text-muted); }
[data-theme=dark] #app .all-sort button[aria-pressed="true"] { border-color: var(--term-accent); color: var(--term-accent-hover); }
</style>
