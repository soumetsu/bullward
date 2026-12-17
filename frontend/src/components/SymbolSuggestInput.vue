<script setup>
// Ticker text input with the same company/ticker suggestions as StockSearch,
// for form fields that only need a symbol (no session picker, no submit).
import { ref, onBeforeUnmount, nextTick, useId } from 'vue'
import { requestJson } from '../api'
import StockIcon from './StockIcon.vue'

const model = defineModel({ type: String, default: '' })
defineProps({ placeholder: String, invalid: Boolean, maxlength: { type: [Number, String], default: 16 } })
const emit = defineEmits(['input', 'pick'])
const uid = useId()
const listId = 'symbol-results-' + uid
const optionId = index => 'symbol-option-' + uid + '-' + index
const items = ref([])
const active = ref(-1)
const open = ref(false)
const message = ref('')
let timer, request

function close() {
  clearTimeout(timer)
  request?.abort()
  open.value = false
  active.value = -1
  items.value = []
}
onBeforeUnmount(close)

function onInput(event) {
  emit('input', event)
  suggest()
}

function suggest() {
  close()
  if (!model.value.trim()) return
  open.value = true
  message.value = 'Searching…'
  timer = setTimeout(lookup, 180)
}

async function lookup() {
  request?.abort()
  const pending = new AbortController()
  request = pending
  try {
    const params = new URLSearchParams({ q: model.value.trim() })
    const result = await requestJson('/api/stocks/search?' + params, { signal: pending.signal })
    if (pending.signal.aborted) return
    items.value = result.items
    message.value = result.available ? 'No matching listings. You can still enter a ticker.' : 'Search unavailable. Enter a ticker directly.'
  } catch {
    if (pending.signal.aborted) return
    message.value = 'Search unavailable. Enter a ticker directly.'
  }
}

function move(step) {
  if (!open.value) suggest()
  if (!items.value.length) return
  const last = items.value.length - 1
  const next = active.value + step
  active.value = next < 0 ? last : next > last ? 0 : next
  nextTick(() => document.getElementById(optionId(active.value))?.scrollIntoView({ block: 'nearest' }))
}

function choose(symbol) {
  model.value = symbol.trim().toUpperCase()
  close()
  emit('pick', model.value)
}

function onEnter(event) {
  // Only intercept Enter when a highlighted suggestion exists; otherwise let the form submit.
  if (!open.value || !items.value[active.value]) return
  event.preventDefault()
  choose(items.value[active.value].symbol)
}
</script>

<template>
  <div class="symbol-suggest" @focusout="!$event.currentTarget.contains($event.relatedTarget) && close()">
    <input v-model="model" type="text" role="combobox" autocomplete="off" spellcheck="false"
           :maxlength="maxlength" :placeholder="placeholder" :aria-invalid="invalid"
           aria-autocomplete="list" :aria-controls="listId" :aria-expanded="open"
           :aria-activedescendant="active >= 0 ? optionId(active) : undefined"
           @focus="$event.target.select()" @input="onInput" @keydown.down.prevent="move(1)" @keydown.up.prevent="move(-1)"
           @keydown.esc="open && ($event.preventDefault(), close())" @keydown.enter="onEnter">
    <div v-if="open" class="suggestions">
      <ul :id="listId" role="listbox" aria-label="Matching stocks">
        <li v-for="(item, index) in items" :id="optionId(index)" :key="item.symbol"
            role="option" :aria-selected="index === active" @mousedown.prevent @click="choose(item.symbol)">
          <StockIcon :symbol="item.symbol"/>
          <div><strong>{{ item.symbol }}</strong><span>{{ item.name }}</span></div>
        </li>
      </ul>
      <small v-if="!items.length" role="status">{{ message }}</small>
    </div>
  </div>
</template>

<style scoped>
.symbol-suggest { position:relative; }
input { width:100%; min-height:39px; font:inherit; padding:7px 10px; border:1px solid #d3ded5; border-radius:6px; background:#ffffff; color:#284c3f; }
input[aria-invalid=true] { border-color:#b91c1c; }
.suggestions { position:absolute; z-index:100; top:calc(100% + 5px); left:0; width:min(370px,calc(100vw - 76px)); max-height:320px; overflow:auto; background:white; border:1px solid #c7d6cb; border-radius:10px; box-shadow:0 10px 28px #102f2226; }
ul { list-style:none; padding:0; margin:0; }
li { display:flex; align-items:center; gap:12px; padding:10px 14px; cursor:pointer; }
li:hover, li[aria-selected=true] { background:#e8f3ec; }
li div span { display:block; margin-top:3px; font-size:13px; color:#496355; }
small { display:block; padding:10px; }
</style>
