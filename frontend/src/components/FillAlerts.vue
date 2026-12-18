<script setup>
import { contractLabel } from '../contractLabel'
import { ref,watch,onMounted,onBeforeUnmount } from 'vue'
import { requestJson } from '../api'
import { claimLease, releaseLease } from '../pollLease'
import { money } from '../portfolioFormatting'
const props=defineProps({profile:String,desk:Boolean,portfolios:Array})
const messages=ref([]), enabled=ref(window.Notification?.permission==='granted')
const key='bullward-fill-cursor:'+props.profile
const leaseKey='bullward-fill-poller:'+props.profile
const owner=globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36)
let timer,closed=false
const seen=new Map()
watch(()=>props.portfolios,books=>{
  for(const book of books??[]){
    const fills=(book.tickets??[]).filter(o=>o.status==='filled')
    const previous=seen.get(book.id)
    const ids=fills.map(o=>[book.id,o.submitted,o.code,o.side,o.qty].join('/'))
    if(previous)fills.forEach((o,i)=>{
      if(previous.has(ids[i]))return
      const body=book.name+' · '+o.side+' '+o.qty+' '+contractLabel(o.code)+' at '+money(o.price)
      messages.value.push({id:ids[i],body})
      if(enabled.value)try{new Notification('Paper trade filled',{body,tag:ids[i]})}catch{enabled.value=false}
    })
    seen.set(book.id,new Set(ids))
  }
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
    for(const f of data.fills) {
      const body=f.name+' · '+(f.side==='buy'?'Bought':'Sold')+' '+f.quantity+' '+f.symbol+' at '+money(f.price)
      messages.value.push({id:f.id,body})
      if(enabled.value) {
        try { new Notification('Paper trade filled',{body,tag:key+f.id}) } catch { enabled.value=false }
      }
    }
  } catch { /* Retry when the workstation reconnects. */ }
  finally { if(!closed) timer=setTimeout(poll,3000) }
}
function onVisibility(){if(!document.hidden){clearTimeout(timer);poll()}}
function onPageHide(){releaseLease(localStorage,leaseKey,owner)}
onMounted(()=>{poll();document.addEventListener('visibilitychange',onVisibility);window.addEventListener('pagehide',onPageHide)})
onBeforeUnmount(()=>{closed=true;clearTimeout(timer);document.removeEventListener('visibilitychange',onVisibility);window.removeEventListener('pagehide',onPageHide);releaseLease(localStorage,leaseKey,owner)})
</script>
<template>
  <aside class="alerts" aria-live="polite">
    <button v-for="m in messages" :key="m.id" @click="messages=messages.filter(x=>x.id!==m.id)">Paper fill · {{ m.body }} ×</button>
  </aside>
  <div v-if="desk" class="notify">In-app fill alerts are on.
    <button v-if="!enabled" @click="enable">Enable desktop notifications</button><span v-else> Desktop notifications allowed.</span>
  </div>
</template>
<style scoped>
.alerts { position:fixed; right:18px; bottom:calc(68px + max(22px, env(safe-area-inset-bottom))); z-index:97; display:grid; gap:6px; max-height:50vh; overflow:auto; max-width:90vw; }
.alerts button { background:#174e3b; color:white; padding:14px; }
.notify { max-width:1380px; margin:14px auto 0; padding-inline:24px; }
</style>
