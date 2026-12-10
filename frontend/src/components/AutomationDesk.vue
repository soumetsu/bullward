<script setup>
import { computed, ref, onMounted, onBeforeUnmount } from 'vue'
import { postJson, requestJson } from '../api'
import FrozenChartCapture from './FrozenChartCapture.vue'
import PaperAccount from './PaperAccount.vue'
const props=defineProps({profile:Object,portfolio:Object,portfolios:Array})
const emit=defineEmits(['select','changed'])
const tickers=ref(new URLSearchParams(location.search).get('symbol') || 'SPY')
const symbols=computed(()=>[...new Set(tickers.value.toUpperCase().split(/[\s,]+/).filter(Boolean))])
const mode=ref('sma'), short=ref(2), long=ref(3), lists=ref([]), state=ref(null)
const error=ref(''), busy=ref(false), renderer=ref(null), feeds=ref({})
const active=computed(()=>!!state.value?.run.enabled)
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
  } catch(e) { if(current(id)) error.value=symbol+' · '+e.message }
}
function connect(id,symbol) {
  if(!current(id)) return
  const ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+
    '/api/candles/live?interval=1m&session=RTH&symbol='+encodeURIComponent(symbol))
  sockets.add(ws)
  feeds.value[symbol]='Connecting'
  ws.onmessage=event=>{
    if(!current(id)) return
    const data=JSON.parse(event.data)
    if(data.symbol!==symbol) return
    feeds.value[symbol]=data.feed_status+' · '+(data.latest_minute || 'Waiting for data')
    for(const row of data.candles) {
      const time=row.candle.timestamp
      if(row.ended && Date.parse(time)+60000>Date.parse(state.value.run.started_at))
        queue=queue.then(()=>process(id,symbol,time))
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
    const result=await postJson(base+'start',{symbol:symbols.value[0],symbols:symbols.value,
      mode:mode.value,short:short.value,long:long.value,interval:'1m',book:props.portfolio.id})
    const id=result.run.id
    if(disposed) return await postJson(base+id+'/stop',{})
    state.value=result
    emit('changed')
    feeds.value={}
    for(const symbol of symbols.value) connect(id,symbol)
    timer=setInterval(()=>refresh(id),2500)
  } catch(e) { error.value=e.message } finally { busy.value=false }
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
  try { lists.value=await requestJson('/api/profiles/'+props.profile.id+'/watchlists') }
  catch(e) { error.value=e.message }
})
onBeforeUnmount(()=>{window.removeEventListener('pagehide',leave);leave()})
</script>
<template>
  <FrozenChartCapture ref="renderer"/>
  <div class="page-heading"><div><span class="eyebrow">Simulation · Regular session</span><h1>Paper Trade automation</h1>
    <p>Keep this page open. Each symbol uses completed one-minute candles and the same portfolio cash.</p></div>
    <strong role="status" class="auto-label" :class="{running: active || portfolio.automated_symbols?.length}">
      (AUTO TRADING) · {{ active ? 'Running' : portfolio.automated_symbols?.length ? 'Running in another view' : 'Stopped' }}
    </strong></div>
  <section class="panel tool-panel">
    <fieldset :disabled="active || busy" class="tool-form">
      <label>Paper portfolio<select :value="portfolio.id" @change="state=null;$emit('select',$event.target.value)">
        <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.name }}</option></select></label>
      <label v-if="lists.length">Use watchlist<select @change="tickers=$event.target.value || tickers">
        <option value="">Choose tickers</option><option v-for="l in lists" :key="l.id" :value="l.rows.map(r=>r.symbol).join(', ')">{{ l.name }}</option></select></label>
      <label>Tickers (up to 12)<input v-model="tickers" placeholder="SPY, AAPL, NVDA"></label>
      <label>Strategy<select v-model="mode"><option value="sma">SMA only</option><option value="openai">OpenAI + SMA</option></select></label>
      <label>Short SMA<input type="number" min="1" v-model.number="short"></label>
      <label>Long SMA<input type="number" min="2" v-model.number="long"></label>
    </fieldset>
    <p v-if="mode==='sma'">Buy on an upward crossover and sell on a downward crossover when shares are held. No model calls.</p>
    <p v-else>OpenAI reviews the chart and account against the crossover rules. Up to two paid model calls per symbol per completed minute use your backend API key. Stop to end new requests.</p>
    <p>Default size is one share. Orders wait for a later eligible trade. Starting replaces any active run for this portfolio. Stopping cancels its pending automated orders.</p>
    <button class="primary-action" :disabled="active || busy || !symbols.length || symbols.length>12 || short<1 || long<=short" @click="start">Start automation</button>
    <button :disabled="!active || busy" @click="stop">Stop automation</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-for="s in symbols" :key="s"><a target="_blank" rel="noopener" :href="'/?source=live&session=RTH&symbol='+encodeURIComponent(s)">{{ s }} ↗</a> {{ active ? feeds[s] : '' }}</p>
  </section>
  <section v-if="state" class="panel tool-panel"><h2>Latest decisions</h2>
    <p>{{ portfolio.name }} · Available cash {{ Number(state.account.cash).toLocaleString('en-US',{style:'currency',currency:'USD'}) }}</p>
    <p v-if="!state.jobs.length">Waiting for a newly completed candle.</p>
    <div class="table-scroll"><table><thead><tr><th>Candle UTC</th><th>Stock</th><th>Signal</th><th>Decision</th><th>Outcome</th></tr></thead>
      <tbody><tr v-for="j in state.jobs" :key="j.id"><td>{{ j.candle }}</td><td>{{ j.symbol }}</td><td>{{ j.crossover || '—' }}</td>
        <td>{{ j.proposal || j.action || '—' }} {{ j.verdict }}<details v-if="j.explanation"><summary>Evidence</summary>{{ j.explanation }}</details></td>
        <td>{{ j.status }} · {{ j.fill_price || j.reason }}</td></tr></tbody></table></div>
  </section>
  <div class="portfolio-grid">
    <PaperAccount :key="portfolio.id" :portfolio-name="portfolio.name" :portfolio-summary="portfolio"
                  :book="portfolio.id" :symbol="portfolio.ticker" live history-only/>
    <aside class="panel tool-panel positions" aria-labelledby="positions-heading">
      <h2 id="positions-heading">Positions <small>{{ portfolio.position_details.length }}</small></h2>
      <small>{{ portfolio.name }}</small>
      <p v-if="!portfolio.position_details.length">No open positions.</p>
      <ul v-else>
        <li v-for="item in portfolio.position_details" :key="item.symbol">
          <div>
            <a :href="'/?source=live&symbol='+encodeURIComponent(item.symbol)" target="_blank" rel="noopener">{{ item.symbol }} ↗</a>
            <small>{{ item.shares.toLocaleString('en-US') }} {{ item.shares === 1 ? 'share' : 'shares' }}</small>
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
  </div>
</template>
<style scoped>
fieldset { border:0; padding:0; margin:0; }
input[type=number] { width:6rem; }
section { margin-bottom:18px; }
.portfolio-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(280px,30%); gap:20px; align-items:start; }
.positions h2 { display:flex; align-items:center; justify-content:space-between; }
.positions ul { list-style:none; margin:12px 0 0; padding:0; }
.positions li { display:flex; justify-content:space-between; gap:12px; padding:15px 0; border-top:1px solid #84958a55; }
.positions a { font-weight:600; }
.positions small { display:block; margin-top:4px; font-weight:400; }
.valuation { text-align:right; font-variant-numeric:tabular-nums; }
@media(max-width:850px) {
  .portfolio-grid { grid-template-columns:minmax(0,1fr); gap:12px; }
  .positions { grid-row:1; margin-bottom:0; }
}
</style>
