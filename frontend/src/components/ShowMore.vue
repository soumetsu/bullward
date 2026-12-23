<script setup>
import { ref, watch } from 'vue'

const props = defineProps({
  storageKey: { type: String, required: true },
  label: { type: String, required: true },
  advanced: Boolean,
  defaultOpen: Boolean,
  as: Object,
})
const open = ref(false)

function key() {
  return `bullward-disclosure:${props.storageKey}`
}

watch(() => props.storageKey, () => {
  let saved
  try { saved = localStorage.getItem(key()) } catch { /* Storage may be disabled. */ }
  open.value = saved == null ? props.defaultOpen : saved === 'open'
}, { immediate: true })

function toggle(event) {
  if (event.target !== event.currentTarget) return
  open.value = event.currentTarget.open
  try { localStorage.setItem(key(), open.value ? 'open' : 'closed') } catch { /* Keep the current view usable. */ }
}
</script>

<template>
  <component :is="as || 'details'" class="automation-disclosure" :open="open" @toggle="toggle">
    <template v-if="!as">
      <summary>{{ open ? (advanced ? 'Hide advanced' : 'Show less') : (advanced ? 'Show advanced' : 'Show more') }} · {{ label }}</summary>
      <div v-if="$slots.default" class="disclosure-body"><slot :open="open" /></div>
    </template>
  </component>
</template>

<style scoped>
.automation-disclosure { margin-block:6px; min-width:0; }
#app .automation-disclosure > :deep(summary) { cursor:pointer; width:fit-content; padding-block:4px; color:var(--term-accent); font-size:.8125rem; font-weight:600; }
#app .automation-disclosure > :deep(summary strong) { color:inherit; }
.automation-disclosure > :deep(summary:focus-visible) { outline:2px solid var(--term-accent); outline-offset:2px; }
.disclosure-body { padding-block:4px; min-width:0; }
</style>
