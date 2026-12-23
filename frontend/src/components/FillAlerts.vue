<script setup>
import { contractLabel } from '../contractLabel'
import { computed, ref,watch,onMounted,onBeforeUnmount } from 'vue'
import { requestJson } from '../api'
import { exitAlertRows } from '../exitAlerts'
import { claimLease, releaseLease } from '../pollLease'
import { money } from '../portfolioFormatting'
const props=defineProps({profile:String,desk:Boolean,portfolios:Array})
const messages=ref([]), enabled=ref(window.Notification?.permission==='granted')
const key='bullward-fill-cursor:'+props.profile
const leaseKey='bullward-fill-poller:'+props.profile
const owner=globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36)
const visibleLimit = 3
const expanded = ref(false)
const clock = ref(Date.now())
const overflow = computed(() => Math.max(0, messages.value.length - visibleLimit))
const visible = computed(() => expanded.value ? messages.value : messages.value.slice(0, visibleLimit))
const signedMoney = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' })
const dismissed = ref(new Set())
const exitAlerts = computed(() => exitAlertRows(props.portfolios, dismissed.value))
let timer, ageTimer, closed=false, announced
const seen=new Map()

function addMessage(id, name, side, trade, realizedPnl, orderTime, sentAt) {
  clock.value = sentAt
  messages.value = [{ id, name, side: side.toUpperCase(), trade, realizedPnl, sentAt,
    orderTime: Date.parse(orderTime) || sentAt }, ...messages.value].sort(
    (a, b) => b.sentAt - a.sentAt || b.orderTime - a.orderTime,
  )
}

function age(sentAt) {
  const seconds = Math.max(0, Math.floor((clock.value - sentAt) / 1000))
  if (seconds < 1) return 'Just now'
  if (seconds < 60) return seconds + 's ago'
  if (seconds < 3600) return Math.floor(seconds / 60) + 'm ago'
  return Math.floor(seconds / 3600) + 'h ago'
}

watch(()=>props.portfolios,books=>{
  const sentAt = Date.now()
  for(const book of books??[]){
    const fills=(book.tickets??[]).filter(o=>o.status==='filled')
    const previous=seen.get(book.id)
    const ids=fills.map(o=>[book.id,o.submitted,o.code,o.side,o.qty].join('/'))
    if(previous)fills.forEach((o,i)=>{
      if(previous.has(ids[i]))return
      const body=book.name+' · '+o.side+' '+o.qty+' '+contractLabel(o.code)+' at '+money(o.price)
      addMessage(ids[i], book.name, o.side, o.qty+' '+contractLabel(o.code)+' at '+money(o.price),
        o.realized_pnl, o.submitted, sentAt)
      if(enabled.value)try{new Notification('Paper trade filled',{body,tag:ids[i]})}catch{enabled.value=false}
    })
    seen.set(book.id,new Set(ids))
  }
},{immediate:true})
watch(()=>exitAlertRows(props.portfolios),rows=>{
  if(!props.portfolios)return
  if(announced&&enabled.value)for(const row of rows)if(!announced.has(row.key))
    try{new Notification('Exit needs attention',{body:row.name+' · '+contractLabel(row.contract)+' · '+row.message,tag:row.key})}catch{enabled.value=false}
  announced=new Set(rows.map(row=>row.key))
},{immediate:true})
async function enable() {
  enabled.value=window.Notification && await Notification.requestPermission()==='granted'
}
async function poll() {
  // One tab per profile polls (hidden tabs too, so desktop fill notifications keep working in the background).
  if(!claimLease(localStorage,leaseKey,owner)) {
    if(!closed)timer=setTimeout(poll,3000)
    return
  }
  try {
    const cursor=localStorage.getItem(key) ?? '-1'
    const data=await requestJson('/api/profiles/'+props.profile+'/fills?after='+cursor)
    if(closed || (localStorage.getItem(key) ?? '-1')!==cursor) return
    localStorage.setItem(key,String(data.cursor))
    const sentAt = Date.now()
    for(const f of data.fills) {
      const body=f.name+' · '+(f.side==='buy'?'Bought':'Sold')+' '+f.quantity+' '+f.symbol+' at '+money(f.price)
      addMessage(f.id, f.name, f.side, f.quantity+' '+f.symbol+' at '+money(f.price),
        f.realized_pnl, f.executed_at, sentAt)
      if(enabled.value) {
        try { new Notification('Paper trade filled',{body,tag:key+f.id}) } catch { enabled.value=false }
      }
    }
  } catch { /* Retry when the workstation reconnects. */ }
  finally { if(!closed) timer=setTimeout(poll,3000) }
}
function onVisibility(){if(!document.hidden){clearTimeout(timer);poll()}}
function onPageHide(){releaseLease(localStorage,leaseKey,owner)}
onMounted(()=>{poll();ageTimer=setInterval(()=>{clock.value=Date.now()},1000);document.addEventListener('visibilitychange',onVisibility);window.addEventListener('pagehide',onPageHide)})
onBeforeUnmount(()=>{closed=true;clearTimeout(timer);clearInterval(ageTimer);document.removeEventListener('visibilitychange',onVisibility);window.removeEventListener('pagehide',onPageHide);releaseLease(localStorage,leaseKey,owner)})
</script>
<template>
  <aside class="alerts" aria-live="polite">
    <button v-for="a in exitAlerts" :key="a.key" type="button" class="exit-alert" data-testid="exit-alert"
            @click="dismissed = new Set([...dismissed, a.key])">
      <strong>Exit needs attention</strong> · {{ a.name }} · {{ contractLabel(a.contract) }} · {{ a.message }}
      <time :datetime="new Date(a.at).toISOString()"> · {{ age(a.at) }}</time> ×
    </button>
    <button v-for="m in visible" :key="m.id" type="button" @click="messages=messages.filter(x=>x.id!==m.id)">
      Paper fill · {{ m.name }} · <strong :class="m.side === 'BUY' ? 'buy' : 'sell'">{{ m.side }}</strong> {{ m.trade }}
      <span v-if="m.side === 'SELL'" :class="{ buy: m.realizedPnl > 0, sell: m.realizedPnl < 0 }">
        · Realized P&amp;L {{ m.realizedPnl == null ? 'unavailable' : signedMoney.format(m.realizedPnl) }}
      </span>
      <time :datetime="new Date(m.sentAt).toISOString()"> · {{ age(m.sentAt) }}</time> ×
    </button>
    <button v-if="overflow" type="button" class="overflow" :aria-expanded="expanded" @click="expanded = !expanded">
      {{ expanded ? 'Show fewer notifications' : '(' + overflow + ' more notification' + (overflow === 1 ? '' : 's') + ')' }}
    </button>
  </aside>
  <div v-if="desk" class="notify">In-app fill alerts are on.
    <button v-if="!enabled" @click="enable">Enable desktop notifications</button><span v-else> Desktop notifications allowed.</span>
  </div>
</template>
<style scoped>
.alerts { position:fixed; right:18px; bottom:calc(68px + max(22px, env(safe-area-inset-bottom))); z-index:97; display:grid; gap:6px; max-height:50vh; overflow:auto; max-width:90vw; }
.alerts button { background:#212121; color:#f4f4f4; padding:14px; text-align:left; }
.alerts .overflow { padding:7px 14px; text-align:center; }
.alerts .exit-alert { border-left:3px solid #ff737b; }
.alerts .exit-alert strong { color:#ff737b; }
.buy { color:#51e391; }
.sell { color:#ff737b; }
time { color:#c5c5c5; white-space:nowrap; }
.notify { max-width:1380px; margin:14px auto 0; padding-inline:24px; }
</style>
