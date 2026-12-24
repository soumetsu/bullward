<script setup>
import {computed,ref,onBeforeUnmount,watch} from 'vue'
import {requestJson,postJson} from '../api'
import HoursPicker from './HoursPicker.vue'
import PricePicks from './PricePicks.vue'
import {expiryLabel} from '../contractLabel'
import {hoursLabel} from '../orderHours'
import {formatQuoteSource} from '../orderTicket'
import {forgetTicket,sendTicket,ticketStorage,unansweredTickets} from '../orderRetry'
const props=defineProps({book:String,symbol:String,remote:Boolean,positions:Array,stockQuote:Object,locked:Boolean,option:Boolean,market:String})
const emit=defineEmits(['ordered'])
const data=ref(null), expiry=ref(''), count=ref(10), center=ref(''), strategy=ref('Single'), legs=ref([])
const busy=ref(false), sending=ref(false), message=ref(''), limit=ref(''), qty=ref(1), side=ref('BUY'), hours=ref('regular')
const fields=['Delta','IV','Open interest','Volume','Change','Last','Bid','Ask']
const keys=['delta','imp_vol','open_interest','volume','change','price','bid','ask']
const columns=[...fields,'Strike',...fields.slice().reverse()]
const pages=ref([]),more=ref(false)
const contracts=computed(()=>pages.value.flatMap(p=>p.contracts))
function rows(page){return [...new Set(page.contracts.map(q=>q.strike))].sort((a,b)=>a-b).map(strike=>{
  const half=kind=>keys.map(key=>({key,q:page.contracts.find(c=>c.strike===strike&&c.kind===kind)}))
  return [...half('CALL'),{strike},...half('PUT').reverse()]
})}
const maxima=computed(()=>Object.fromEntries(['volume','open_interest'].map(k=>[k,Math.max(1,...contracts.value.map(q=>Number(q[k])||0))])))
const sample=computed(()=>contracts.value.find(q=>q.time))
const owned=computed(()=>(props.positions||[]).filter(p=>p.instrument==='OPTION'&&p.symbol.slice(0,-15)===props.symbol))
async function showHeld(code){
  const suffix=code.slice(-15)
  strategy.value='Single'
  expiry.value='20'+suffix.slice(0,2)+'-'+suffix.slice(2,4)+'-'+suffix.slice(4,6)
  center.value=Number(suffix.slice(7))/1000
  await load()
  const q=contracts.value.find(item=>item.symbol===code)
  if(q?.bid)select(q,'bid')
}
const held=computed(()=>props.option?legs.value[0]?.symbol:props.symbol)
const total=computed(()=>Number(limit.value)*qty.value*(props.option?100:1))
const quoted=computed(()=>(props.option?legs.value[0]:props.stockQuote)??null)
const quotedNote=computed(()=>{
  const q=quoted.value
  if(!q)return ''
  const time=props.option?q.time:q.quote_time_ms
  return [props.option?q.source:formatQuoteSource(q.source,{delayed:q.delayed}),q.delayed||q.delay>0?(q.delay?q.delay+' min delay':'Delayed'):'',
    time?'quote '+new Date(time).toLocaleTimeString():''].filter(Boolean).join(' · ')
})
// A local option order never rests: it fills at the quoted price at once, or it is declined.
const misses=computed(()=>{
  const q=quoted.value,price=Number(limit.value),buy=side.value==='BUY',name=buy?'ask':'bid',market=Number(q?.[name])
  if(props.remote||!props.option||!q||!(price>0))return ''
  if(!(market>0))return 'No '+name+' is quoted now. A local option order does not wait, so without one it is declined.'
  if(buy?price>=market:price<=market)return ''
  return (buy?'Below':'Above')+' the '+name+' of $'+market.toFixed(2)+(q.time?' from '+new Date(q.time).toLocaleTimeString():'')+
    '. A local option order does not wait: at that '+name+' it is declined.'
})
const strategies={
 Single:'Select an ask to buy or a bid to sell an owned contract.',
 Vertical:'Preview a long first leg and short second leg of the same type at different strikes.',
 Straddle:'Preview a long call and long put at the same strike.',
 Strangle:'Preview a long put below a long call strike.'
}
const preview=computed(()=>{
  const [a,b]=legs.value
  if(!a||!b)return 'Select two contracts to compare premiums.'
  const vertical=strategy.value==='Vertical'
  const valid=vertical?a.kind===b.kind&&a.strike!==b.strike:a.kind!==b.kind&&(strategy.value==='Straddle'?a.strike===b.strike:
    (a.kind==='PUT'?a.strike<b.strike:b.strike<a.strike))
  if(!valid)return 'Choose a pair matching this strategy.'
  const second=vertical?b.bid:b.ask
  if(!Number(a.ask)||!Number(second))return 'Premium unavailable.'
  const net=100*(Number(a.ask)+(vertical?-1:1)*Number(second))
  return 'Estimated '+(net<0?'credit':'debit')+' $'+Math.abs(net).toFixed(2)+' per pair · preview only'
})
let controller,timer
const nextDate=computed(()=>data.value?.dates.slice().sort().find(d=>d>pages.value.at(-1)?.expiry))
async function append(){
  if(!nextDate.value||more.value||busy.value)return
  more.value=true
  const current=controller
  try{
    const p=new URLSearchParams({symbol:props.symbol,count:count.value,expiry:nextDate.value})
    if(center.value)p.set('center',center.value)
    const page=await requestJson('/api/options?'+p,{signal:current.signal})
    if(controller===current)pages.value.push(page)
  }catch(e){if(!current.signal.aborted)message.value=e.message}
  finally{more.value=false}
}
function scrollEnd({target:t}){
  if(t.scrollTop+t.clientHeight>=t.scrollHeight-75)append()
}
async function load(auto=false){
  if(!props.option||sending.value||(auto&&more.value))return
  controller?.abort()
  const next=controller=new AbortController()
  if(!auto){pages.value=[];data.value=null;legs.value=[];message.value='';busy.value=true}
  try{
    const params=new URLSearchParams({symbol:props.symbol,count:count.value})
    if(expiry.value)params.set('expiry',expiry.value)
    if(center.value)params.set('center',center.value)
    const r=await requestJson('/api/options?'+params,{signal:next.signal})
    if(next!==controller)return
    const refreshed=[r]
    for(const page of pages.value.slice(1)){
      params.set('expiry',page.expiry)
      refreshed.push(await requestJson('/api/options?'+params,{signal:next.signal}))
    }
    if(next!==controller)return
    pages.value=refreshed
    data.value=r
    if(!r.dates.includes(r.expiry))r.dates.push(r.expiry)
    expiry.value=r.expiry
    legs.value=legs.value.map(l=>contracts.value.find(q=>q.symbol===l.symbol)).filter(Boolean)
  }catch(e){if(!next.signal.aborted){message.value=e.message;data.value=null;legs.value=[]}}
  finally{if(next===controller)busy.value=false}
}
watch(()=>props.option,enabled=>{
  clearInterval(timer);controller?.abort();legs.value=[];limit.value='';message.value='';busy.value=false
  if(enabled){load();timer=setInterval(()=>{if(!document.hidden&&!busy.value)load(true)},30000)}
},{immediate:true})
watch(strategy,()=>{legs.value=[];limit.value=''})
onBeforeUnmount(()=>{clearInterval(timer);controller?.abort()})
function select(q,key){
  if(strategy.value!=='Single'){legs.value=legs.value.length===1&&legs.value[0].expiry===q.expiry?[legs.value[0],q]:[q];return}
  legs.value=[q];side.value=key==='bid'?'SELL':'BUY';limit.value=q[key];message.value=''
}
// Only the price that the order really uses looks pressed. The row shows which contract is chosen.
const inUse=(q,key)=>strategy.value==='Single'&&legs.value[0]?.symbol===q.symbol&&key===(side.value==='SELL'?'bid':'ask')&&Number(limit.value)===Number(q[key])
function spark(values){
  const lo=Math.min(...values),span=Math.max(...values)-lo
  return values.map((v,i)=>[2+54*i/(values.length-1),span?16-14*(v-lo)/span:9].join(',')).join(' ')
}
const dated=date=>{const {day,dte}=expiryLabel(date);return dte?day+' · '+dte:day}
const feedOf=q=>[q?.source,(q?.delay??'?')+' min delay'].filter(Boolean).join(' · ')
function fmt(q,k){
  if(q?.[k]==null)return '—'
  if(k==='imp_vol')return (100*q[k]).toFixed(2)+'%'
  return k==='volume'||k==='open_interest'?Number(q[k]).toLocaleString():q[k]
}
const storage=ticketStorage(), unanswered=ref([])
function readUnanswered(){unanswered.value=unansweredTickets(storage,props.book)}
watch(()=>props.book,readUnanswered,{immediate:true})
function dismiss(request){forgetTicket(storage,request);readUnanswered()}
async function order(saved){
  if((!saved&&!held.value)||sending.value||props.locked)return
  sending.value=true;message.value=''
  const intent=saved??{book:props.book,code:held.value,option:props.option,side:side.value,quantity:qty.value,limit:limit.value,
    ...(!props.option&&hours.value!=='regular'?{hours:hours.value}:{})}
  try{
    const r=await sendTicket(storage,intent,request=>postJson('/api/paper/tickets',request))
    message.value=r.status+' · '+r.message;emit('ordered');if(!saved)limit.value=''
  }catch(e){message.value=e.message}
  finally{sending.value=false;readUnanswered()}
}
</script>
<template>
<section class="chain">
  <template v-if="option">
    <p v-if="owned.length">Open contracts <button v-for="p in owned" :key="p.symbol" @click="showHeld(p.symbol)">{{p.shares}} × {{p.symbol}} · View</button></p>
    <div class="tool-form">
      <label>Expiration<select v-model="expiry" @change="load()"><option v-for="d in data?.dates??[]" :key="d" :value="d">{{dated(d)}}</option></select></label>
      <label>Exact date<input type="date" v-model="expiry" @change="load()"></label>
      <label>Strikes<select v-model="count" @change="load()"><option v-for="n in [5,10,20,40]" :key="n">{{n}}</option></select></label>
      <label>Center strike<input type="number" min="0" step="any" placeholder="Near spot" v-model="center" @change="load()"></label>
      <label>Strategy<select v-model="strategy"><option v-for="(_,s) in strategies" :key="s">{{s}}</option></select></label>
      <button @click="load()" :disabled="busy">Refresh chain</button>
    </div>
    <p v-if="busy" role="status">Reading Webull contracts and quotes…</p>
    <template v-if="data">
      <p><b>{{symbol}} · ${{data.spot}}</b> · {{sample?.source||'Quotes unavailable'}}
        <strong v-if="sample"> · {{sample.delay==null?'Delay unknown':sample.delay+' min delay'}} · sample quote {{new Date(sample.time).toLocaleString()}}</strong></p>
      <small>Updates every 30 seconds. IV lines start after two distinct quotes. Bars compare visible contracts. Hover for quote time.</small>
      <div class="scroll" v-if="contracts.length" @scroll="scrollEnd">
        <table aria-label="Option chain">
          <thead><tr><th colspan="8">Calls</th><th>{{symbol}}</th><th colspan="8">Puts</th></tr>
            <tr><th v-for="(name,i) in columns" :key="i">{{name}}</th></tr></thead>
          <tbody v-for="page in pages" :key="page.expiry"><tr><th colspan="17" class="expiry" data-testid="chain-expiry"><div><strong>{{expiryLabel(page.expiry).day}}</strong> <b>{{expiryLabel(page.expiry).dte}}</b> <small>{{feedOf(page.contracts[0])}}</small></div></th></tr><tr v-for="row in rows(page)" :key="row[8].strike">
            <td v-for="({strike,q,key},i) in row" :key="i" :class="{strike,chosen:q&&legs.some(l=>l.symbol===q.symbol)}"
                :title="q?.time?q.symbol+' · '+new Date(q.time).toLocaleString()+' · '+q.delay+' min delay':''">
              <b v-if="strike">{{strike}}</b>
              <button v-else-if="q&&(key==='bid'||key==='ask')" :disabled="!(Number(q[key])>0)||sending" :aria-pressed="inUse(q,key)"
                :aria-label="q.kind+' '+q.strike+' '+key+' '+fmt(q,key)" @click="select(q,key)">{{fmt(q,key)}}</button>
              <span v-else-if="maxima[key]" class="bar" :style="{'--width':100*(Number(q?.[key])||0)/maxima[key]+'%'}">{{fmt(q,key)}}</span>
              <template v-else>{{fmt(q,key)}}
                <svg v-if="key==='imp_vol'&&q?.history?.length>1" viewBox="0 0 58 18" aria-label="Observed implied volatility">
                  <polyline :points="spark(q.history)" fill="none" stroke="currentColor" stroke-width="1.7"/>
                </svg>
              </template>
            </td>
          </tr></tbody>
        </table>
        <button v-if="nextDate" :disabled="more" @click="append">{{more?"Loading…":"Next expiration · "+dated(nextDate)}}</button>
      </div>
      <p v-else>No standard contracts returned for this expiry.</p>
      <p>{{strategies[strategy]}}</p>
      <strong v-for="q in legs" :key="q.symbol" data-testid="chosen-contract">{{q.kind}} · {{q.strike}} · {{dated(q.expiry)}} &nbsp; </strong>
      <p v-if="strategy!=='Single'">{{preview}} · Multi-leg submission disabled.</p>
    </template>
  </template>
  <form v-if="!option||(strategy==='Single'&&held)" class="tool-form" @submit.prevent="order()">
    <label>Side<select v-model="side"><option>BUY</option><option>SELL</option></select></label>
    <label>{{option?'Contracts':'Shares'}}<input type="number" min="1" step="1" required v-model.number="qty"></label>
    <label>Limit (USD)<input type="number" min=".0001" step=".0001" required v-model="limit"></label>
    <PricePicks :bid="quoted?.bid" :ask="quoted?.ask" :side="side" :option="option" :value="limit" :note="quotedNote" :disabled="sending||locked" @pick="limit=$event"/>
    <HoursPicker v-if="!option&&remote" v-model="hours" :market="market" remote :disabled="sending||locked"/>
    <strong>${{total.toFixed(2)}} at limit</strong>
    <button :class="side === 'BUY' ? 'action-buy' : 'action-sell'" :disabled="sending||locked||!limit">{{side}} · {{remote?'Webull paper':'Local paper'}}</button>
  </form>
  <p v-if="misses" class="term-warn-text" data-testid="limit-misses">{{misses}}</p>
  <small>{{remote?'Webull sandbox DAY limits. Manage resting orders in Webull PaperTrade.':'Local options fill immediately at the quoted ask or bid if within your limit. Otherwise the order is declined.'}}
    <template v-if="!option&&remote"> A DAY order ends by 8 PM ET. Webull takes 24-hour orders only for the stocks and ETFs that it trades overnight.</template>
    <template v-if="option"> Options trade in regular hours only. Standard contracts × 100. Long positions only. Close local contracts before expiry. No automatic exercise or settlement.</template></small>
  <p v-for="t in unanswered" :key="t.request_id">No final answer yet: {{t.side}} {{t.quantity}} {{t.code}} at {{t.limit}}<template v-if="t.hours"> · {{hoursLabel(t.hours)}}</template>
    <button :disabled="sending||locked" title="Sends the same order with its original ID, so it cannot fill twice" @click="order(t)">Send again</button>
    <button :disabled="sending" title="Forget this order here. Check your order history first" @click="dismiss(t)">Dismiss</button></p>
  <p role="status">{{message}}</p>
</section>
</template>
<style scoped>
.chain{margin:16px 0;min-width:0}
.scroll{overflow:auto;max-height:440px;margin:12px 0}
table{width:100%;font-variant-numeric:tabular-nums;border-collapse:separate;border-spacing:0}
td,th{text-align:center;padding:6px 5px;font-size:12px}
thead{position:sticky;top:0;z-index:1;background:var(--term-surface)}
thead tr:first-child th{font-size:13px;border-bottom:1px solid var(--term-border-strong)}
.expiry{text-align:left;background:var(--term-surface-alt);padding:10px 8px;border-top:1px solid var(--term-border-strong)}
.expiry div{position:sticky;left:8px;display:inline-flex;flex-wrap:wrap;align-items:baseline;gap:4px 12px;color:var(--term-text)}
.expiry strong{font-size:18px;line-height:1.2}
.expiry b{padding:2px 8px;border:1px solid var(--term-border-strong);border-radius:var(--term-radius);font-size:14px}
.expiry small{font-size:12px;font-weight:500;color:var(--term-text-muted)}
.strike{background:#82959136;font-weight:700}
.bar{display:block;padding:6px 3px;background:linear-gradient(90deg,#efb52e55 var(--width),transparent var(--width))}
svg{display:block;width:52px;height:17px;margin:auto;color:#298fb4}
input{max-width:145px}
.chain>small{display:block;margin-top:10px}
</style>
