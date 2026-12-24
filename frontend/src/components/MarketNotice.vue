<script setup>
// The strip under the top bar when the market is closed or closes early, today or on the next weekday.
import { onBeforeUnmount, onMounted } from 'vue'
import { requestJson } from '../api'
import { READ_MS, marketDays, refreshMarketDays } from '../marketDays'

let asked = 0
function read() {
  if (document.hidden || Date.now() - asked < READ_MS) return
  asked = Date.now()
  refreshMarketDays(requestJson)
}
const timer = setInterval(read, 30_000)
onMounted(() => { read(); document.addEventListener('visibilitychange', read) })
onBeforeUnmount(() => { clearInterval(timer); document.removeEventListener('visibilitychange', read) })
</script>

<template>
  <div v-if="marketDays.notices.length" class="market-notice" role="status" data-testid="market-notice">
    <span v-for="notice in marketDays.notices" :key="notice.day">{{ notice.text }}</span>
  </div>
</template>

<style>
#app .market-notice { display:flex; flex-wrap:wrap; justify-content:center; gap:2px 18px; padding:6px 16px; border-bottom:1px solid var(--term-warn-border); background:var(--term-warn-soft); color:var(--term-warn); font-size:13px; font-weight:600; line-height:1.4; text-align:center; }
#app .market-notice span { color:inherit; }
#app .welcome-dialog .market-notice { justify-content:flex-start; margin-top:14px; border:1px solid var(--term-warn-border); border-radius:var(--term-radius); text-align:left; }
</style>
