<script setup>
import { computed, ref } from 'vue'
import ExplainButton from '../ExplainButton.vue'
import { MARKET_PRIMERS } from '../../markets'

const props = defineProps({ assetClass: { type: String, required: true } })
const primer = computed(() => MARKET_PRIMERS[props.assetClass] ?? null)
const storageKey = computed(() => `bullward-primer-open:${props.assetClass}`)
const open = ref(true)
try {
  const saved = localStorage.getItem(storageKey.value)
  if (saved === 'closed') open.value = false
} catch { /* ignore */ }

function toggle(event) {
  if (event.target !== event.currentTarget) return
  open.value = event.currentTarget.open
  try { localStorage.setItem(storageKey.value, open.value ? 'open' : 'closed') } catch { /* ignore */ }
}
</script>

<template>
  <details v-if="primer" class="primer-card" :open="open" @toggle="toggle" data-testid="market-primer">
    <summary>
      <strong>{{ primer.title }}</strong>
      <small>Compared to equities &amp; options · click any ? for instant definitions or Ask AI</small>
    </summary>
    <div class="primer-body">
      <div class="primer-grid">
        <div v-for="[head, desc] in primer.comparisons" :key="head" class="primer-col">
          <h4>{{ head }}</h4>
          <p>{{ desc }}</p>
        </div>
      </div>
      <div class="primer-terms">
        <span class="primer-label">Key terms:</span>
        <span v-for="term in primer.terms" :key="term" class="primer-term">
          {{ term }} <ExplainButton :term="term" :section="primer.section" />
        </span>
      </div>
    </div>
  </details>
</template>

<style scoped>
.primer-card {
  border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 6px;
  padding: 8px 12px; background: var(--term-surface, #fff);
}
.primer-card summary { cursor: pointer; display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px; font-size: 13px; }
.primer-card summary small { color: var(--term-text-muted, #64748b); }
.primer-body { margin-top: 10px; display: grid; gap: 10px; }
.primer-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.primer-col { padding: 8px 10px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; }
.primer-col h4 { margin: 0 0 4px; font-size: 12px; text-transform: uppercase; letter-spacing: .05em; color: var(--term-accent, #1d4ed8); }
.primer-col p { margin: 0; font-size: 12.5px; line-height: 1.45; }
.primer-terms { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px; }
.primer-label { font-weight: 700; color: var(--term-text-muted, #64748b); }
.primer-term { display: inline-flex; align-items: center; gap: 2px; padding: 1px 6px; border: 1px solid var(--term-border, #e2e8f0); border-radius: 4px; }
</style>
