<script setup>
// Multi-ticker textarea with company/ticker autocomplete for the token at the caret.
// Typing "apple" or "ap" suggests listings such as AAPL or APP. Tab or Enter accepts
// the highlighted suggestion, arrows move through the list and Escape dismisses it.
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { requestJson } from '../api'
import StockIcon from './StockIcon.vue'

const props = defineProps({
  modelValue: { type: String, default: '' },
  disabled: Boolean,
  rows: { type: Number, default: 2 },
  placeholder: { type: String, default: '' },
  describedby: { type: String, default: undefined },
})
const emit = defineEmits(['update:modelValue'])

const SEPARATOR = /[\s,;]/
const listId = 'ticker-suggest-' + Math.random().toString(36).slice(2, 8)
const box = ref(null)
const items = ref([])
const active = ref(0)
const open = ref(false)
const status = ref('')
let token = null
let timer
let request

const highlighted = computed(() => items.value[active.value] ?? null)
const hint = computed(() => {
  if (!highlighted.value || !token) return ''
  return highlighted.value.symbol
})

function close() {
  clearTimeout(timer)
  request?.abort()
  open.value = false
  items.value = []
  active.value = 0
  status.value = ''
  token = null
}
onBeforeUnmount(close)

function caretToken(el) {
  const text = el.value
  const caret = el.selectionStart ?? text.length
  if (caret !== (el.selectionEnd ?? caret)) return null
  let start = caret
  while (start > 0 && !SEPARATOR.test(text[start - 1])) start -= 1
  let end = caret
  while (end < text.length && !SEPARATOR.test(text[end])) end += 1
  const query = text.slice(start, end).trim()
  return query ? { start, end, query } : null
}

function onInput(event) {
  emit('update:modelValue', event.target.value)
  refresh(event.target)
}

function refresh(el) {
  const next = caretToken(el)
  if (!next) return close()
  if (token && next.query === token.query && next.start === token.start) { token = next; return }
  clearTimeout(timer)
  request?.abort()
  token = next
  open.value = true
  status.value = 'Searching…'
  timer = setTimeout(() => lookup(next.query), 180)
}

async function lookup(query) {
  const pending = new AbortController()
  request = pending
  try {
    const result = await requestJson('/api/stocks/search?' + new URLSearchParams({ q: query }), { signal: pending.signal })
    if (pending.signal.aborted || token?.query !== query) return
    items.value = (result.items ?? []).slice(0, 8)
    active.value = 0
    status.value = items.value.length ? '' : result.available ? 'No matching listings.' : 'Search unavailable. Type tickers directly.'
    if (!items.value.length && result.available) open.value = false
  } catch {
    if (pending.signal.aborted) return
    items.value = []
    status.value = 'Search unavailable. Type tickers directly.'
  }
}

function accept(item = highlighted.value) {
  const el = box.value
  if (!item || !token || !el) return false
  const text = el.value
  const before = text.slice(0, token.start)
  let after = text.slice(token.end).replace(/^[\s,;]+/, '')
  const insert = item.symbol + ', '
  const value = before + insert + after
  const caret = before.length + insert.length
  close()
  emit('update:modelValue', value)
  nextTick(() => { el.focus(); el.setSelectionRange(caret, caret) })
  return true
}

function move(step) {
  if (!items.value.length) return
  const last = items.value.length - 1
  const next = active.value + step
  active.value = next < 0 ? last : next > last ? 0 : next
  nextTick(() => document.getElementById(`${listId}-${active.value}`)?.scrollIntoView({ block: 'nearest' }))
}

function onKeydown(event) {
  if (!open.value || !items.value.length) {
    if (event.key === 'Escape' && open.value) { event.preventDefault(); close() }
    return
  }
  if (event.key === 'ArrowDown') { event.preventDefault(); move(1) }
  else if (event.key === 'ArrowUp') { event.preventDefault(); move(-1) }
  else if ((event.key === 'Tab' && !event.shiftKey) || event.key === 'Enter') {
    if (accept()) event.preventDefault()
  } else if (event.key === 'Escape') { event.preventDefault(); close() }
}
</script>

<template>
  <div class="ticker-textarea" @focusout="!$event.currentTarget.contains($event.relatedTarget) && close()">
    <textarea ref="box" :value="modelValue" :rows="rows" :placeholder="placeholder" :disabled="disabled"
              spellcheck="false" autocomplete="off" role="combobox" aria-autocomplete="list"
              :aria-expanded="open && items.length > 0" :aria-controls="listId"
              :aria-activedescendant="open && highlighted ? `${listId}-${active}` : undefined"
              :aria-describedby="describedby"
              @input="onInput" @keydown="onKeydown" @click="refresh($event.target)"></textarea>
    <div v-if="open && (items.length || status)" class="ticker-suggestions">
      <ul v-if="items.length" :id="listId" role="listbox" aria-label="Matching tickers">
        <li v-for="(item, index) in items" :id="`${listId}-${index}`" :key="item.symbol" role="option"
            :aria-selected="index === active" @mousedown.prevent @mouseenter="active = index" @click="accept(item)">
          <StockIcon :symbol="item.symbol"/>
          <div><strong>{{ item.symbol }}</strong><span>{{ item.name }}</span></div>
          <kbd v-if="index === active" aria-hidden="true">Tab</kbd>
        </li>
      </ul>
      <small v-else role="status">{{ status }}</small>
      <small v-if="hint" class="ticker-hint" aria-live="polite">Tab or Enter adds {{ hint }} · ↑↓ to choose · Esc to dismiss</small>
    </div>
  </div>
</template>

<style scoped>
.ticker-textarea { position: relative; }
.ticker-textarea textarea { width: 100%; box-sizing: border-box; }
.ticker-suggestions { position: absolute; z-index: 120; top: calc(100% + 4px); left: 0; width: min(380px, 100%); background: white; border: 1px solid #c7d6cb; border-radius: 10px; box-shadow: 0 10px 28px #102f2226; }
ul { list-style: none; padding: 0; margin: 0; max-height: 280px; overflow: auto; }
li { display: flex; align-items: center; gap: 12px; padding: 8px 12px; cursor: pointer; }
li[aria-selected=true] { background: #e8f3ec; }
li div { flex: 1; min-width: 0; }
li div span { display: block; margin-top: 2px; font-size: 12px; color: #496355; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
kbd { font: 600 10px/1 ui-monospace, monospace; padding: 3px 5px; border: 1px solid #b9cbbf; border-radius: 4px; color: #496355; }
small { display: block; padding: 8px 12px; font-size: 12px; }
.ticker-hint { border-top: 1px solid #e1e9e3; color: #5b7366; }
</style>
