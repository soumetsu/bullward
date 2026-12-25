<script setup>
// Prompt 90: put the chart's ticker on a saved watchlist, or take it off, without leaving the chart.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { routeHref } from '../routes'
import { announceWatchlists, hasHoldings, onWatchlists, watchlistSymbolUrl } from '../watchlists'

const props = defineProps({ profile: { type: Object, required: true }, symbol: { type: String, required: true } })
const path = '/api/profiles/' + props.profile.id + '/watchlists'
const lists = ref(null)
const open = ref(false)
const busy = ref(false)
const error = ref('')
const done = ref('')
const root = ref(null)
const trigger = ref(null)
const place = ref({})
const WIDTH = 270, EDGE = 12
const watching = computed(() => (lists.value ?? []).some(list => entry(list)))
const entry = list => list.rows.find(row => row.symbol === props.symbol)
const reads = new AbortController()
let asked = 0

async function load() {
  const turn = ++asked
  try {
    const found = await requestJson(path, { signal: reads.signal })
    if (turn === asked) { lists.value = found; error.value = '' }
  } catch (cause) { if (turn === asked && !reads.signal.aborted) error.value = cause.message }
}
async function change(work, text) {
  if (busy.value) return
  busy.value = true
  error.value = done.value = ''
  try {
    await work()
    done.value = text
    announceWatchlists()          // this button reads the lists again too
  } catch (cause) { error.value = cause.message } finally { busy.value = false }
}
const toggle = list => entry(list)
  ? change(() => requestJson(watchlistSymbolUrl(props.profile.id, list.id, props.symbol), { method: 'DELETE' }), `${props.symbol} removed from ${list.name}.`)
  : change(() => requestJson(watchlistSymbolUrl(props.profile.id, list.id, props.symbol), { method: 'PUT' }), `${props.symbol} added to ${list.name}.`)
const create = () => change(() => postJson(path, { name: 'Watchlist', symbols: [props.symbol] }), `${props.symbol} added to a new watchlist.`)
// The last ticker of a list and one with imported holdings are only removed on the Watchlists page.
const kept = list => {
  const row = entry(list)
  if (row && hasHoldings(row)) return `${props.symbol} has imported holdings in this list. Remove it on the Watchlists page.`
  return row && list.rows.length === 1 ? `${props.symbol} is the only ticker of this list. Delete the list on the Watchlists page.` : ''
}
function close(refocus) {
  if (!open.value) return
  open.value = false
  if (refocus) trigger.value?.focus()
}
function press(list) {
  if (!kept(list)) return toggle(list)
  error.value = ''
  done.value = kept(list)
}
function showMenu() {
  error.value = done.value = ''
  open.value = !open.value
  if (!open.value) return
  // Under the button, and always inside the window however narrow it is.
  const { left, right } = trigger.value.getBoundingClientRect(), room = document.documentElement.clientWidth
  const width = Math.min(WIDTH, room - 2 * EDGE)
  place.value = { width: width + 'px', left: Math.max(EDGE, Math.min(right - width, room - EDGE - width)) - left + 'px' }
  load()
}
const outside = event => { if (!root.value?.contains(event.target)) close() }
let stop
const moved = () => close()
onMounted(() => {
  load()
  window.addEventListener('resize', moved)
  stop = onWatchlists(load)
  document.addEventListener('pointerdown', outside)
})
onBeforeUnmount(() => { stop(); reads.abort(); window.removeEventListener('resize', moved); document.removeEventListener('pointerdown', outside) })
watch(() => props.symbol, () => { close(); error.value = done.value = '' })
</script>

<template>
  <div ref="root" class="watch-button" @keydown.esc.stop="close(true)" @focusout="$event.relatedTarget && outside({ target: $event.relatedTarget })">
    <button ref="trigger" type="button" :aria-expanded="open" aria-controls="watch-menu" data-testid="watch-toggle"
            :title="watching ? symbol + ' is on a watchlist' : 'Add ' + symbol + ' to a watchlist'" @click="showMenu">
      <span aria-hidden="true">{{ watching ? '★' : '☆' }}</span> {{ watching ? 'Watching' : 'Watch' }}</button>
    <div v-if="open" id="watch-menu" class="watch-menu" :style="place" role="group" :aria-label="'Watchlists with ' + symbol">
      <p v-if="!lists && !error" role="status">Loading watchlists…</p>
      <button v-for="list in lists ?? []" :key="list.id" type="button" class="watch-row" :aria-pressed="Boolean(entry(list))"
              :aria-disabled="busy || Boolean(kept(list))" :title="kept(list) || undefined" @click="press(list)">
        <span aria-hidden="true">{{ entry(list) ? '✓' : '+' }}</span><strong>{{ list.name }}</strong>
        <small>{{ kept(list) ? 'Added' : `${list.rows.length} ${list.rows.length === 1 ? 'ticker' : 'tickers'}` }}</small>
      </button>
      <button v-if="lists && !lists.length" type="button" class="watch-row" :aria-disabled="busy" @click="create">
        <span aria-hidden="true">+</span><strong>New watchlist with {{ symbol }}</strong></button>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-else-if="done" role="status" data-testid="watch-done">{{ done }}</p>
      <a :href="routeHref('watchlists')">Manage watchlists</a>
    </div>
  </div>
</template>

<style scoped>
.watch-button { position:relative; display:inline-block; }
.watch-menu { position:absolute; z-index:120; top:calc(100% + 5px); box-sizing:border-box; max-height:340px; overflow:auto; padding:6px; background:var(--term-surface); color:var(--term-text); border:1px solid var(--term-border-strong); border-radius:8px; box-shadow:0 10px 28px #00000038; text-align:left; font-size:13px; }
#app .watch-menu .watch-row { display:flex; align-items:center; gap:9px; width:100%; min-height:36px; padding:6px 9px; border:0; border-radius:5px; background:transparent; color:var(--term-text); text-align:left; font-size:13px; }
#app .watch-menu .watch-row:hover:not([aria-disabled=true]) { background:var(--term-hover); }
#app .watch-menu .watch-row[aria-disabled=true] { cursor:default; }
#app .watch-row span { width:1em; color:var(--term-accent); font-weight:700; }
.watch-row strong { flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-weight:600; }
#app .watch-row small, #app .watch-menu p { color:var(--term-text-muted); font-size:12px; }
.watch-menu p { margin:6px 9px; }
.watch-menu a { display:block; margin:6px 9px 4px; font-size:12px; }
</style>
