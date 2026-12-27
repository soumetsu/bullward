<script setup>
import { computed, inject, nextTick, onBeforeUnmount, ref, useId, useTemplateRef } from 'vue'
import { buildExplainQuestion, explainInChatKey, getGlossaryEntry } from '../explain'

const props = defineProps({ term: { type: String, required: true }, section: { type: String, required: true } })
const explainInChat = inject(explainInChatKey, null)
const question = computed(() => buildExplainQuestion(props.term, props.section))
const entry = computed(() => getGlossaryEntry(props.term, props.section))
const id = useId()
const open = ref(false), place = ref({})
const anchor = useTemplateRef('anchor'), panel = useTemplateRef('panel')

// Fixed to the viewport and clamped inside it; it opens above the "?" when there is no room below.
function position() {
  const at = anchor.value?.getBoundingClientRect(), box = panel.value
  if (!at || !box) return
  const view = document.documentElement
  const left = Math.max(8, Math.min(at.left, view.clientWidth - box.offsetWidth - 8))
  const below = at.bottom + 6
  const top = below + box.offsetHeight <= view.clientHeight - 8 ? below : Math.max(8, at.top - box.offsetHeight - 6)
  place.value = { left: left + 'px', top: top + 'px' }
}
function outside(event) {
  if (!panel.value?.contains(event.target) && !anchor.value?.contains(event.target)) close()
}
function onKey(event) {
  if (event.key !== 'Escape') return
  event.stopPropagation()
  close(true)
}
function listen(method) {
  document[method]('pointerdown', outside, true)
  document[method]('keydown', onKey, true)
  window[method]('resize', position)
  window[method]('scroll', position, true)
}
function close(refocus = false) {
  if (!open.value) return
  open.value = false
  listen('removeEventListener')
  if (refocus) anchor.value?.focus()
}
async function toggle() {
  if (open.value) return close()
  open.value = true
  listen('addEventListener')
  await nextTick()
  position()
  panel.value?.focus({ preventScroll: true })
}
function ask() {
  const text = question.value
  close()
  explainInChat(text)
}
onBeforeUnmount(() => close())
</script>

<template>
  <button v-if="entry" ref="anchor" type="button" class="explain-button" :aria-label="'Explain ' + term" :title="'Explain ' + term"
          aria-haspopup="dialog" :aria-expanded="open" :aria-controls="open ? id : undefined" @click.stop.prevent="toggle">
    <span aria-hidden="true">?</span>
  </button>
  <Teleport v-if="open" to="body">
    <div :id="id" ref="panel" class="explain-popover" role="dialog" :aria-labelledby="id + '-title'" tabindex="-1" :style="place" @click.stop>
      <div class="explain-head">
        <strong :id="id + '-title'">{{ entry.title }}</strong>
        <button type="button" class="explain-close" aria-label="Close definition" @click="close(true)">×</button>
      </div>
      <p>{{ entry.summary }}</p>
      <button v-if="explainInChat && question" type="button" class="explain-ask" @click="ask">Ask AI chat →</button>
    </div>
  </Teleport>
</template>

<style scoped>
#app .explain-button {
  display:inline-grid; place-items:center; vertical-align:middle;
  inline-size:24px; block-size:24px; min-height:0; padding:0;
  border:0; border-radius:var(--term-radius); background:transparent; color:var(--term-accent);
  font:600 11px/1 var(--term-mono);
}
.explain-button span { display:grid; place-items:center; inline-size:15px; block-size:15px; border:1px solid; border-radius:50%; }
#app .explain-button:hover, #app .explain-button:focus-visible { background:var(--term-accent-soft); color:var(--term-accent-hover); }
.explain-popover {
  position:fixed; z-index:1000; box-sizing:border-box; inline-size:min(300px, calc(100vw - 16px)); max-block-size:calc(100vh - 16px); overflow:auto;
  padding:8px 10px 10px; border:1px solid var(--term-border-strong); border-radius:var(--term-radius);
  background:var(--term-surface); color:var(--term-text); font-size:13px; line-height:1.45; font-weight:400; text-align:left;
  overflow-wrap:anywhere; white-space:normal;
}
.explain-head { display:flex; align-items:start; justify-content:space-between; gap:8px; }
.explain-popover p { margin:4px 0 0; color:var(--term-text); }
.explain-popover button { min-height:0; border-radius:var(--term-radius); background:transparent; cursor:pointer; }
.explain-popover .explain-close { flex:none; padding:0 6px; border:0; color:var(--term-text-muted); font-size:16px; line-height:1.3; }
.explain-popover .explain-ask { margin-top:8px; padding:3px 8px; border:1px solid var(--term-border-strong); color:var(--term-accent); font-size:12px; font-weight:600; }
</style>
