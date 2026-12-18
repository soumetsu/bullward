<script setup>
import { ref, onMounted } from 'vue'
import { requestJson, postJson } from '../api'
import { money } from '../portfolioFormatting'
import { accountKind } from '../accounts.js'
import { chartHref } from '../routes'
import HoldingsImport from './HoldingsImport.vue'
const props = defineProps({ profile:Object, portfolios:Array })
const path = '/api/profiles/' + props.profile.id + '/watchlists'
const lists = ref([]), draft = ref(null), error = ref(''), busy = ref(false), blocked = ref(false)
function edit(item) {
  blocked.value = false
  draft.value = { id:item?.id, name:item?.name || '', tag:item?.tag || null,
    text:item?.rows.map(r=>r.symbol).join(', ') || '', data:'' }
}
async function load() {
  try { lists.value = await requestJson(path) } catch(e) { error.value=e.message }
}
async function save() {
  busy.value=true
  error.value=''
  try {
    const { text,...fields } = draft.value
    await postJson(path,{...fields,symbols:text.toUpperCase().split(/[\s,]+/).filter(Boolean)})
    draft.value=null
    await load()
  } catch(e) { error.value=e.message } finally { busy.value=false }
}
onMounted(load)
</script>
<template>
  <div class="page-heading"><div><span class="label">{{ profile.name }}</span><h1>Watchlists</h1>
    <p>Lists belong to your account. A portfolio tag is optional and never moves shares.</p></div>
    <button class="primary-action" @click="edit(null)" :disabled="!!draft">New watchlist</button></div>
  <p role="alert" v-if="error">{{ error }}</p>
  <form v-if="draft" class="panel tool-panel" @submit.prevent="save">
    <div class="tool-form">
      <label>Name<input required maxlength="48" v-model="draft.name"></label>
      <label><span><img v-if="portfolios.find(p=>p.id===draft.tag)?.webull" class="webull-logo" src="/webull.png" alt="Webull">Portfolio tag</span><select v-model="draft.tag"><option :value="null">No tag</option>
        <option v-for="p in portfolios" :key="p.id" :value="p.id">{{ p.symbol }} {{ p.name }} · {{ accountKind(p).label }}</option></select></label>
      <label>Tickers, separated by commas<input v-model="draft.text" placeholder="SPY, NVDA, VOO"></label>
    </div>
    <HoldingsImport @change="draft.data=$event" @blocked="blocked=$event"/>
    <p>Remove a ticker from the field to drop it. Imported rows add or replace matching symbols.</p>
    <button :disabled="blocked || busy" class="primary-action">Save watchlist</button>
    <button type="button" @click="draft=null" :disabled="busy">Cancel</button>
  </form>
  <p v-if="!lists.length && !draft">Create a list with tickers or import your holdings.</p>
  <section class="panel tool-panel" v-for="list in lists" :key="list.id">
    <div class="page-heading"><div><h2>{{ list.name }}</h2>{{ list.rows.length }} symbols · <span v-if="portfolios.find(p=>p.id===list.tag)" class="list-tag" :data-kind="accountKind(portfolios.find(p=>p.id===list.tag)).id"><img v-if="portfolios.find(p=>p.id===list.tag)?.webull" class="webull-logo" src="/webull.png" alt="">{{ accountKind(portfolios.find(p=>p.id===list.tag)).short }} · {{ portfolios.find(p=>p.id===list.tag).symbol }} {{ portfolios.find(p=>p.id===list.tag).name }}</span><template v-else>No portfolio tag</template></div>
      <button :disabled="!!draft" @click="edit(list)">Edit watchlist</button></div>
    <small>Prices and P&amp;L reflect the CSV snapshot. Select a ticker for its live chart.</small>
    <div class="table-scroll"><table><thead><tr><th>Ticker</th><th>Shares</th><th>Price</th><th>Value</th><th>Gain / loss</th></tr></thead>
      <tbody><tr v-for="r in list.rows" :key="r.symbol"><td><a :href="chartHref({ symbol: r.symbol })">{{ r.symbol }}</a></td>
        <td>{{ r.shares ?? '—' }}</td><td>{{ r.price == null ? '—' : money(r.price) }}</td>
        <td>{{ r.value == null ? '—' : money(r.value) }}</td><td>{{ r.gain == null ? '—' : money(r.gain) }}</td></tr></tbody></table></div>
  </section>
</template>

<style>
.list-tag { display: inline-flex; align-items: center; gap: 5px; padding: 1px 6px; border: 1px solid var(--term-border-strong); border-radius: 2px; font: 600 11.5px/1.5 var(--term-mono); color: var(--term-text-muted); }
.list-tag[data-kind="webull_paper"] { color: #0b5cad; }
.list-tag .webull-logo { width: 12px; height: 12px; }
[data-theme=dark] #app .list-tag { color: var(--term-text-muted); }
[data-theme=dark] #app .list-tag[data-kind="webull_paper"] { color: #60a5fa; }
</style>
