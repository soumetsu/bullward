<script setup>
import { ref, watch, onBeforeUnmount, nextTick } from 'vue'
import { requestJson } from '../api'
import StockIcon from './StockIcon.vue'

const props = defineProps({ symbol: String, disabled: Boolean, sessions: Object, session: String })
const emit = defineEmits(['select', 'session'])
const input = ref(props.symbol)
const items = ref([])
const active = ref(-1)
const open = ref(false)
const message = ref('')
const error = ref('')
let timer, request

function close() {
  clearTimeout(timer)
  request?.abort()
  open.value = false
  active.value = -1
  items.value = []
}
watch(() => props.symbol, value => { input.value = value; close() })
onBeforeUnmount(close)

function suggest() {
  close()
  error.value = ''
  const query = input.value.trim()
  if (!query) return
  open.value = true
  message.value = 'Searching…'
  timer = setTimeout(lookup, 180)
}

async function lookup() {
  request?.abort()
  const pending = new AbortController()
  request = pending
  try {
    const params = new URLSearchParams({ q: input.value.trim() })
    const result = await requestJson('/api/stocks/search?' + params, { signal: pending.signal })
    if (pending.signal.aborted) return false
    items.value = result.items
    message.value = result.available ? 'No matching listings. You can still enter a ticker.' : 'Search unavailable. Enter a ticker directly.'
  } catch {
    if (pending.signal.aborted) return false
    message.value = 'Search unavailable. Enter a ticker directly.'
  }
  return true
}

function move(step) {
  if (!open.value) suggest()
  if (!items.value.length) return
  const last = items.value.length - 1
  const next = active.value + step
  active.value = next < 0 ? last : next > last ? 0 : next
  nextTick(() => document.getElementById('stock-option-' + active.value)?.scrollIntoView({ block: 'nearest' }))
}

function choose(symbol) {
  if (props.disabled) return
  const value = symbol.trim().toUpperCase()
  if (!/^[A-Z][A-Z0-9.\-]{0,15}$/.test(value)) {
    error.value = 'Enter one stock ticker or choose a suggestion.'
    return
  }
  close()
  error.value = ''
  input.value = value
  emit('select', value)
}
async function submit() {
  const query = input.value.trim()
  if (items.value[active.value]) return choose(items.value[active.value].symbol)
  if (open.value && message.value === 'Searching…') {
    clearTimeout(timer)
    if (!await lookup()) return
  }
  choose(items.value[0]?.symbol ?? query)
}
</script>

<template>
  <form class="stock-search" role="search" @submit.prevent="submit"
        @focusout="!$event.currentTarget.contains($event.relatedTarget) && close()">
    <input id="chart-ticker" v-model="input" type="search" role="combobox" aria-label="Search stocks by company or ticker"
           placeholder="Company or ticker" autocomplete="off" spellcheck="false" maxlength="100"
           aria-autocomplete="list" aria-controls="stock-results" :aria-expanded="open"
           :aria-activedescendant="active >= 0 ? 'stock-option-' + active : undefined"
           title="Press / or Ctrl+K to search" aria-keyshortcuts="/ Control+K Meta+K"
           :disabled="disabled" @focus="$event.target.select()" @input="suggest"
           @keydown.down.prevent="move(1)" @keydown.up.prevent="move(-1)" @keydown.esc.prevent="close">
    <select aria-label="Trading session" :value="session" :disabled="disabled"
            @focus="close" @change="emit('session', $event.target.value)">
      <option v-for="(label, key) in sessions" :key="key" :value="key">{{ label }}</option>
    </select>
    <div v-if="open" class="suggestions">
      <ul id="stock-results" role="listbox" aria-label="Matching stocks">
        <li v-for="(item, index) in items" :id="'stock-option-' + index" :key="item.symbol"
            role="option" :aria-selected="index === active" @mousedown.prevent @click="choose(item.symbol)">
          <StockIcon :symbol="item.symbol"/>
          <div><strong>{{ item.symbol }}</strong><span>{{ item.name }}</span></div>
        </li>
      </ul>
      <small v-if="!items.length" role="status">{{ message }}</small>
    </div>
    <small v-if="error" id="ticker-error" role="alert">{{ error }}</small>
  </form>
</template>

<style scoped>
.stock-search { position:relative; display:flex; align-items:center; flex-wrap:wrap; gap:6px; margin-right:auto; max-width:100%; flex:1 1 255px; }
select { width:auto; font-size:14px; }
input { flex:1 1 110px; max-width:245px; min-width:0; padding:9px 12px; border:1px solid #aabdb1; border-radius:7px; font:inherit; color:inherit; }
.suggestions { position:absolute; z-index:100; top:calc(100% + 5px); left:0; width:min(370px,calc(100vw - 76px)); max-height:320px; overflow:auto; background:white; border:1px solid #c7d6cb; border-radius:10px; box-shadow:0 10px 28px #102f2226; }
ul { list-style:none; padding:0; margin:0; }
li { display:flex; align-items:center; gap:12px; padding:10px 14px; cursor:pointer; }
li:hover, li[aria-selected=true] { background:#e8f3ec; }
li div span { display:block; margin-top:3px; font-size:13px; color:#496355; }
small { display:block; padding:10px; }
#ticker-error { color:#982e27; flex-basis:100%; }
</style>
