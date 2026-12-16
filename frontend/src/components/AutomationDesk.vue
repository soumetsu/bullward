<script setup>
import { contractLabel } from '../contractLabel'
import { dayChange } from '../portfolioFormatting'
import { computed, ref, watch, onMounted, onBeforeUnmount } from 'vue'
import { postJson, requestJson, patchJson } from '../api'
import FrozenChartCapture from './FrozenChartCapture.vue'
import PaperAccount from './PaperAccount.vue'
import StockIcon from './StockIcon.vue'
import AutomationAdvanced from './AutomationAdvanced.vue'
import AutomationInsights from './AutomationInsights.vue'
import {
  BUILTIN_MODES, COMBINED_PREFIX, buildRiskOverrides, buildStartPayload, normalizeAutomationOptions, resolveStrategyChoice,
} from '../automationOptions'
const props=defineProps({profile:Object,portfolio:Object,portfolios:Array})
const emit=defineEmits(['select','changed'])
const tickers=ref(new URLSearchParams(location.search).get('symbol') || 'SPY')
const symbols=computed(()=>[...new Set(tickers.value.toUpperCase().split(/[\s,;]+/).filter(Boolean))])
const invalid=computed(()=>symbols.value.filter(s=>!/^[A-Z][A-Z0-9.-]{0,15}$/.test(s)))
function append(items) { tickers.value=[...new Set([...symbols.value,...items])].join(', ') }
function addList(event) {
  const list=lists.value.find(l=>l.id===event.target.value)
  if(list) append(list.rows.map(r=>r.symbol))
  event.target.value=''
}
const strategies = BUILTIN_MODES
const mode=ref('sma'), short=ref(2), long=ref(3), lists=ref([]), state=ref(null)
// Wave 2 engine settings. The backend evaluates signals, gates, sizing and exits; the page only sends choices.
const engineOptions=ref(normalizeAutomationOptions(null)), optionsError=ref('')
const combined=ref(''), ignoreNews=ref(true), supervisor=ref(false), riskValues=ref({})
let ignoreNewsTouched=false
const choice=computed({
  get:()=>combined.value?COMBINED_PREFIX+combined.value:mode.value,
  set:value=>{
    const next=resolveStrategyChoice(value)
    mode.value=next.mode
    combined.value=next.strategy||''
    short.value=mode.value==='ema'?9:2
    long.value=mode.value==='ema'?21:3
  },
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
    if(!ignoreNewsTouched)ignoreNews.value=next.ignoreNewsDefault
    riskValues.value={...next.riskDefaults,...riskCheck.value.overrides}
    if(combined.value&&!next.combined.some(s=>s.name===combined.value))choice.value='sma'
  } catch(e) { optionsError.value='Engine options unavailable. Combined strategies and advanced thresholds are hidden. '+e.message }
}
const error=ref(''), busy=ref(false), renderer=ref(null), feeds=ref({})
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
  tickers.value=saved.symbols.join(', ')
  mode.value=saved.mode
  short.value=saved.short
  long.value=saved.long
  options.value=saved.mixed?'both':saved.options
  combined.value=saved.strategy&&engineOptions.value.combined.some(s=>s.name===saved.strategy)?saved.strategy:''
  if(combined.value)mode.value='sma'
  if(typeof saved.ignore_news==='boolean'){ignoreNews.value=saved.ignore_news;ignoreNewsTouched=true}
  if(typeof saved.supervisor==='boolean')supervisor.value=saved.supervisor
  if(saved.risk_overrides&&typeof saved.risk_overrides==='object')riskValues.value={...engineOptions.value.riskDefaults,...saved.risk_overrides}
}
watch(()=>props.portfolio.id,()=>{options.value=false;if(props.portfolio.webull){mode.value='openai';combined.value=''}},{immediate:true})
const savingRisk=ref(false)
const riskHelp={
  conservative:'Buy one share only when this ticker has no open position.',
  balanced:'Use the configured order sizes, normally one share.',
  aggressive:'Triple the configured buy and sell sizes. The model can favor a crossover with mixed secondary indicators.',
}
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
const base='/api/paper/automation/'
const sockets=new Set()
let timer, queue=Promise.resolve(), disposed=false
function current(id) { return !disposed && active.value && state.value.run.id===id }
function closeFeeds() {
  clearInterval(timer)
  for (const socket of sockets) socket.close()
  sockets.clear()
}
async function refresh(id) {
  try {
    const next=await requestJson(base+id)
    if (!current(id)) return
    state.value=next
    if (!next.run.enabled) closeFeeds()
  } catch(e) { if(current(id)) error.value=e.message }
}
async function process(id,symbol,timestamp) {
  if(!current(id)) return
  try {
    const job=await postJson(base+id+'/candles',{symbol,timestamp,interval:'1m',
      book:state.value.run.book,short:short.value,long:long.value})
    if(current(id) && job.status==='awaiting_capture') {
      const payload={}
      try { payload.image_url=await renderer.value.take(job.snapshot) }
      catch(e) { payload.capture_error=e.message.slice(0,300) }
      if(current(id)) await postJson(base+id+'/jobs/'+job.id+'/analyze',payload)
    }
    await refresh(id)
    if(error.value.startsWith(symbol+' · '))error.value=''
  } catch(e) { if(current(id)) error.value=symbol+' · '+e.message }
}
function connect(id,symbol) {
  if(!current(id)) return
  const ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+
    '/api/candles/live?interval=1m&session=RTH&symbol='+encodeURIComponent(symbol))
  sockets.add(ws)
  const queued=new Set()
  feeds.value[symbol]='Connecting'
  ws.onmessage=event=>{
    if(!current(id)) return
    const data=JSON.parse(event.data)
    if(data.symbol!==symbol) return
    feeds.value[symbol]=data.feed_status+' · '+(data.latest_minute || 'Waiting for data')
    for(const row of data.candles) {
      const time=row.candle.timestamp
      if(row.ended && !queued.has(time) && Date.parse(time)+60000>Date.parse(state.value.run.started_at)){
        queued.add(time)
        queue=queue.then(()=>process(id,symbol,time))
      }
    }
  }
  ws.onclose=()=>{
    sockets.delete(ws)
    if(current(id)) {
      feeds.value[symbol]='Disconnected · retrying'
      setTimeout(()=>connect(id,symbol),3000)
    }
  }
}
async function start() {
  busy.value=true
  error.value=''
  try {
    const riskOverrides=riskCheck.value.overrides
    const result=await postJson(base+'start',buildStartPayload({symbol:symbols.value[0],symbols:symbols.value,
      webull_paper:!!props.portfolio.webull,options:mode.value==="openai"&&!!options.value,mixed:mode.value==="openai"&&options.value==="both",mode:mode.value,short:short.value,long:long.value,interval:'1m',book:props.portfolio.id},
      {strategy:combined.value||null,ignoreNews:ignoreNews.value,supervisor:supervisor.value,riskOverrides}))
    previous.value={symbols:[...symbols.value],mode:mode.value,short:short.value,long:long.value,options:!!options.value,mixed:options.value==='both',
      strategy:combined.value||null,ignore_news:ignoreNews.value,supervisor:supervisor.value,risk_overrides:{...riskOverrides}}
    const id=result.run.id
    if(disposed) return await postJson(base+id+'/stop',{})
    state.value=result
    emit('changed')
    feeds.value={}
    for(const symbol of symbols.value) connect(id,symbol)
    timer=setInterval(()=>refresh(id),2500)
  } catch(e) { error.value=e.message } finally { busy.value=false }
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
    if(active.value){state.value.run.enabled=false;closeFeeds()}
    emit('changed')
  }catch(e){result.value=e.message}
  finally{busy.value=false}
}
async function stop() {
  busy.value=true
  try {
    state.value=await postJson(base+state.value.run.id+'/stop',{})
    emit('changed')
    closeFeeds()
  } catch(e) { error.value='Stop unconfirmed. '+e.message } finally { busy.value=false }
}
function leave() {
  disposed=true
  closeFeeds()
  if(active.value) fetch(base+state.value.run.id+'/stop',{method:'POST',keepalive:true}).catch(()=>{})
}
onMounted(async()=>{
  window.addEventListener('pagehide',leave)
  loadEngineOptions()
  try { lists.value=await requestJson('/api/profiles/'+props.profile.id+'/watchlists') }
  catch(e) { error.value=e.message }
})
onBeforeUnmount(()=>{closedRead?.abort();window.removeEventListener('pagehide',leave);leave()})
</script>
<template>
  <FrozenChartCapture ref="renderer"/>
  <div class="page-heading"><div><span class="eyebrow">Simulation · Regular session</span><h1>Paper Trade automation</h1>
    <p>Keep this page open. Each symbol uses completed one-minute candles and the same portfolio cash.</p></div>
    <strong role="status" class="auto-label" :class="{running: active || portfolio.automated_symbols?.length}">
      (AUTO TRADING) · {{ active ? 'Running' : portfolio.automated_symbols?.length ? 'Running in another view' : 'Stopped' }}
    </strong></div>
  <section class="panel tool-panel">
    <fieldset :disabled="active || busy || savingRisk" class="tool-form">
      <label><span><img v-if="portfolio.webull" class="webull-logo" src="/webull.png" alt="Webull">Paper portfolio</span><select :value="portfolio.id" @change="state=null;$emit('select',$event.target.value)">
        <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
      <label>Strategy<select v-model="choice" data-testid="automation-strategy">
        <option v-for="s in strategies" :key="s.id" :disabled="portfolio.webull&&s.id!=='openai'" :value="s.id">{{ s.name }}</option>
        <optgroup v-if="engineOptions.combined.length" label="Combined signals · server engine">
          <option v-for="s in engineOptions.combined" :key="s.id" :disabled="portfolio.webull" :value="s.id">{{ s.label }}</option>
        </optgroup></select></label>
      <label v-if="!combined && !['rsi','macd'].includes(mode)">Short {{ mode==='ema' ? 'EMA' : 'SMA' }}<input type="number" min="1" v-model.number="short"></label>
      <label v-if="!combined && !['rsi','macd'].includes(mode)">Long {{ mode==='ema' ? 'EMA' : 'SMA' }}<input type="number" min="2" v-model.number="long"></label>
    </fieldset>
    <fieldset :disabled="active || busy" class="tool-form engine-toggles">
      <label class="toggle"><input type="checkbox" v-model="ignoreNews" data-testid="automation-ignore-news" @change="ignoreNewsTouched=true">
        <span>Ignore news<small>{{ ignoreNews ? 'Decisions use price data only.' : engineOptions.newsAvailable ? 'The backend adds recent Massive headlines to AI review context.' : 'News is not configured on the backend, so runs behave as if news is ignored.' }}</small></span></label>
      <label class="toggle"><input type="checkbox" v-model="supervisor" data-testid="automation-supervisor">
        <span>AI supervisor<small>{{ supervisor ? 'Adds asynchronous regime, strategy and catalyst review. It never sits in the order path. May make paid model calls.' : 'Off. No supervisor model calls.' }}</small></span></label>
    </fieldset>
    <p v-if="optionsError" class="options-note">{{ optionsError }}</p>
    <AutomationAdvanced v-model="riskValues" :defaults="engineOptions.riskDefaults" :loaded="engineOptions.loaded && Object.keys(engineOptions.riskDefaults).length>0" :disabled="active || busy"/>
    <div v-if="mode==='openai'" class="risk-settings">
      <label>OpenAI risk<select :value="portfolio.risk_level" :disabled="savingRisk || busy" @change="setRisk">
        <option value="conservative">Conservative</option><option value="balanced">Balanced</option>
        <option value="aggressive">Aggressive</option>
      </select></label>
      <label>Trade instrument<select v-model="options" :disabled="active||busy">
        <option :value="false">Shares</option><option :value="true">Options</option><option value="both">Shares + options</option>
      </select></label>
      <div>{{ options===true ? ({conservative:'One contract per entry. The model favors waiting on mixed evidence.',balanced:'Use the configured contract count, normally one.',aggressive:'Triple the configured contract count. The model can accept mixed secondary evidence.'})[portfolio.risk_level] : riskHelp[portfolio.risk_level] }}
        <small>Saved for {{ portfolio.name }}. Applies to future decisions, including during a run. Existing orders stay unchanged. Crossover, review and balance checks still apply.</small>
      </div>
    </div>
    <p v-if="mode==='openai'&&options==='both'">The AI compares shares and long options. It can submit one checked order per ticker per candle or skip. Risk sizing applies to both.</p>
    <p v-if="mode==='openai'&&options">Long options only. An up cross can open a call and a down cross can open a put. An opposite signal exits first. The agent reviews a near-money contract beyond today. Each contract represents 100 shares. Aggressive triples the default contract count. Sandbox quotes may be delayed. Close local positions before expiry.</p>
    <p v-if="portfolio.webull"><b>Webull PaperTrade</b> · Starting sends approved DAY limits to the sandbox. Stop leaves submitted orders at Webull. Manage them there. Last sync {{new Date(portfolio.synced).toLocaleString()}}.</p>
    <fieldset :disabled="active || busy || savingRisk" class="tool-form">
      <div class="ticker-editor">
        <label>Tickers · {{ symbols.length }} / 30
          <textarea v-model="tickers" rows="2" spellcheck="false" placeholder="SPY, AAPL, NVDA" aria-describedby="ticker-help"></textarea>
        </label>
        <small id="ticker-help">Paste tickers separated by commas, spaces or new lines. Duplicates count once.</small>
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
    <p v-if="mode==='openai'">Up to two paid model calls per symbol per completed minute use your backend API key. Stop to end new requests.</p>
    <p v-else>No model calls. Sell signals only apply to shares held in this portfolio.</p>
    <p v-if="!portfolio.webull && !(mode==='openai' && options)">Orders wait for a later eligible trade. Starting replaces any active run for this portfolio. Stopping cancels its pending automated orders.</p>
    <p v-if="mode==='openai'">On restart, the AI reviews the last outcome and available intervening candles for each ticker. Missed signals are never replayed.</p>
    <div class="automation-actions">
    <button v-if="previous&&!active" :disabled="busy" @click="restore">Restore last settings</button>
    <button class="primary-action" :disabled="active || busy || savingRisk || !symbols.length || symbols.length>30 || invalid.length || short<1 || long<=short || riskInvalid" @click="start">{{portfolio.webull?'Start Webull paper automation':'Start automation'}}</button>
    <button :disabled="!active || busy" @click="stop">Stop automation</button>
    <button v-if="!portfolio.webull" :disabled="busy" @click="liquidate">Liquidate AI positions…</button>
    <small v-else>Close Webull positions individually. Broker history may omit manual trades.</small>
    </div>
    <p role="status" v-if="result">{{result}}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-for="s in symbols" :key="s"><a target="_blank" rel="noopener" :href="'/?source=live&session=RTH&symbol='+encodeURIComponent(s)">{{ s }} ↗</a> {{ active ? feeds[s] : '' }}</p>
  </section>
  <section v-if="state" class="panel tool-panel"><details open><summary><strong>Latest decisions · {{ String(state.run.strategy||mode).split('-')[0].toUpperCase() }}</strong></summary>
    <AutomationInsights :state="state" :symbols="state.run.symbols ?? symbols"/>
    <p>{{ portfolio.name }} · Available cash {{ Number(state.account.cash).toLocaleString('en-US',{style:'currency',currency:'USD'}) }}</p>
    <p v-if="!state.jobs.length">Waiting for a newly completed candle.</p>
    <div class="table-scroll"><table><thead><tr><th>Candle UTC</th><th>Stock</th><th>Signal</th><th>Decision</th><th>Outcome</th></tr></thead>
      <tbody><tr v-for="j in (more ? state.jobs : state.jobs.slice(0,5))" :key="j.id"><td>{{ j.candle }}</td><td>{{ j.symbol }}</td><td>{{ j.crossover || '—' }}</td>
        <td>{{ j.proposal || j.action || '—' }} {{ j.verdict }}<details v-if="j.handoff"><summary>Restart handoff</summary>
          Last cutoff {{j.handoff.last_cutoff}} · {{j.handoff.status}} · {{j.handoff.outcome}}
          <p>{{j.handoff.observed_minutes}} recorded minutes across {{j.handoff.elapsed_minutes}} elapsed · {{j.handoff.crossover_count}} crossovers
          <span v-if="j.handoff.change_percent!=null"> · {{j.handoff.change_percent}}%</span></p>{{j.handoff.coverage}}
        </details><details v-if="j.explanation"><summary>Evidence</summary>{{ j.explanation }}</details></td>
        <td>{{ j.status }} · {{ j.fill_price || j.reason }}</td></tr></tbody></table></div>
    <button v-if="state.jobs.length>5" :aria-expanded="more" @click="more=!more">{{more?'Show less':'Show more ('+(state.jobs.length-5)+')'}}</button></details>
  </section>
  <div class="portfolio-grid">
    <PaperAccount :key="portfolio.id" :portfolio-name="portfolio.name" :portfolio-summary="portfolio"
                  :book="portfolio.id" :symbol="portfolio.ticker" live history-only/>
    <div class="positions-column">
      <aside class="panel tool-panel positions" aria-labelledby="positions-heading">
        <h2 id="positions-heading">Positions <small>{{ portfolio.position_details.length }}</small></h2>
        <small>{{ portfolio.name }}</small>
        <p v-if="!portfolio.position_details.length">No open positions.</p>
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
        <small v-if="portfolio.estimated">Some values use imported prices or cost until a market price is available.</small>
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
.risk-settings { display:flex; flex-wrap:wrap; align-items:center; gap:16px; padding:14px; background:#65897615; border-radius:8px; }
.risk-settings label { display:grid; gap:5px; }
.risk-settings div { flex:1 1 260px; }
.risk-settings small { display:block; margin-top:5px; }
fieldset + fieldset, .risk-settings { margin-block:14px; }
.ticker-editor textarea { box-sizing:border-box; width:100%; resize:vertical; font:inherit; color:inherit; background:transparent; border:1px solid #82988c; border-radius:6px; padding:10px; }
.ticker-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
.ticker-actions button { display:inline-flex; align-items:center; gap:7px; padding:6px 12px; overflow-wrap:anywhere; }
.ticker-actions .stock-icon { width:23px; height:23px; border-radius:5px; font-size:10px; }
fieldset { border:0; padding:0; margin:0; }
input[type=number] { width:6rem; }
section { margin-bottom:18px; }
.portfolio-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(280px,30%); gap:20px; align-items:start; }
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
@media(max-width:850px) {
  .portfolio-grid { grid-template-columns:minmax(0,1fr); gap:12px; }
  .positions-column { grid-row:1; }
}
</style>
