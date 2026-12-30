<script setup>
// One portfolio switcher for every page. The visible face shows account type, symbol, name, value and daily %;
// a native <select> layered over it does the choosing, so keyboard, screen readers and touch pickers behave natively.
import { computed, useId } from 'vue'
import AutomationBadge from './AutomationBadge.vue'
import { ALL_PORTFOLIOS, automationCountLabel, automationLabel, switcherGroups, switcherOptions } from '../accounts.js'

const props = defineProps({
  portfolios: { type: Array, default: () => [] },
  modelValue: { type: String, default: '' },
  label: { type: String, default: 'Paper portfolio' },
  // Accessible name of the select; defaults to the label. Pages with two switchers give each a distinct name.
  ariaLabel: { type: String, default: '' },
  includeAll: Boolean,
  disabled: Boolean,
  compact: Boolean,
  hideLabel: Boolean,
})
const emit = defineEmits(['update:modelValue', 'change'])
const uid = useId()
const options = computed(() => switcherOptions(props.portfolios, { includeAll: props.includeAll }))
const groups = computed(() => switcherGroups(options.value))
const current = computed(() => options.value.find(item => item.value === props.modelValue) ?? options.value[0] ?? null)
const trend = item => item?.day_change_percent > 0 ? 'up' : item?.day_change_percent < 0 ? 'down' : 'flat'

function choose(event) {
  const value = event.target.value
  if (value === props.modelValue) return
  emit('update:modelValue', value)
  emit('change', value)
}
</script>

<template>
  <div class="pf-switch" :class="{ compact, disabled, all: current?.value === ALL_PORTFOLIOS }" :data-kind="current?.kind.id">
    <span v-if="!hideLabel" :id="'pf-label-' + uid" class="pf-switch-label">{{ label }}</span>
    <div class="pf-switch-face">
      <span class="pf-kind" :data-kind="current?.kind.id" aria-hidden="true">
        <img v-if="current?.webull" class="pf-logo" src="/webull.png" alt="">{{ current?.kind.short }}
      </span>
      <span class="pf-glyph" aria-hidden="true">{{ current?.symbol }}</span>
      <span class="pf-name" aria-hidden="true">{{ current?.name ?? 'No portfolio' }}</span>
      <AutomationBadge :automation="current?.automation" :counts="current?.counts" strong />
      <span class="pf-figures" aria-hidden="true">
        <span class="pf-value">{{ current?.value_text }}</span>
        <span class="pf-day" :data-trend="trend(current)">{{ current?.day_text }}</span>
      </span>
      <svg class="pf-caret" width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 4.5 6 8l3.5-3.5" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>
      <select class="pf-native" :value="current?.value" :disabled="disabled || !options.length"
              :aria-label="ariaLabel || label" :title="[current?.text, automationLabel(current?.automation) || automationCountLabel(current?.counts)].filter(Boolean).join(' · ')" data-testid="portfolio-switcher" @change="choose">
        <template v-for="group in groups" :key="group.label || 'top'">
          <optgroup v-if="group.label" :label="group.label">
            <option v-for="item in group.options" :key="item.value" :value="item.value">{{ item.text }}</option>
          </optgroup>
          <template v-else>
            <option v-for="item in group.options" :key="item.value" :value="item.value">{{ item.text }}</option>
          </template>
        </template>
      </select>
    </div>
  </div>
</template>

<style>
.pf-switch { display: grid; gap: 4px; min-width: 0; font-variant-numeric: tabular-nums; }
.pf-switch-label { font-size: 10.5px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--term-text-muted, #52606d); }
.pf-switch-face {
  position: relative; display: flex; align-items: center; gap: 8px; min-height: 36px; padding: 0 30px 0 6px;
  border: 1px solid var(--term-border-strong, #b4c0ca); border-radius: var(--term-radius, 3px);
  background: var(--term-surface, #fff); color: var(--term-text, #111827); min-width: 0;
}
.pf-switch-face:hover { border-color: var(--term-accent, #1d4ed8); }
.pf-switch-face:focus-within { outline: 2px solid var(--term-accent, #1d4ed8); outline-offset: 1px; }
.pf-switch.disabled .pf-switch-face { opacity: .6; }
.pf-switch .pf-native { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; padding: 0; opacity: 0; cursor: pointer; font-size: 16px; }
.pf-switch .pf-native:disabled { cursor: not-allowed; }
.pf-kind {
  display: inline-flex; align-items: center; gap: 4px; flex: none; height: 20px; padding: 0 6px;
  border: 1px solid currentColor; border-radius: 2px; font: 700 9.5px/1 var(--term-mono, monospace); letter-spacing: .06em;
  color: #475569; background: transparent;
}
.pf-kind[data-kind="webull_paper"] { color: #0b5cad; }
.pf-kind[data-kind="linked_live"] { color: var(--term-sell, #c62828); }
.pf-kind[data-kind="all"] { color: var(--term-accent, #1d4ed8); }
.pf-logo { width: 12px; height: 12px; border-radius: 2px; }
.pf-glyph { flex: none; width: 18px; text-align: center; font-size: 15px; }
.pf-name { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 650; font-size: 14px; }
.pf-figures { display: inline-flex; align-items: baseline; gap: 8px; flex: none; font-family: var(--term-mono, monospace); font-size: 12.5px; }
.pf-value { color: var(--term-text, #111827); }
.pf-day[data-trend="up"] { color: var(--term-pos, #15803d); }
.pf-day[data-trend="down"] { color: var(--term-neg, #b91c1c); }
.pf-day[data-trend="flat"] { color: var(--term-text-muted, #52606d); }
.pf-caret { position: absolute; right: 10px; top: 50%; transform: translateY(-50%); color: var(--term-text-muted, #52606d); pointer-events: none; }
.pf-switch.compact .pf-switch-face { min-height: 30px; gap: 6px; }
.pf-switch.compact .pf-name { font-size: 13px; }
.pf-switch.compact .pf-figures { font-size: 11.5px; }
@media (max-width: 560px) {
  .pf-figures { flex-direction: column; align-items: flex-end; gap: 0; font-size: 11px; line-height: 1.25; }
  .pf-glyph { display: none; }
}
/* The global dark theme recolors every span/strong at id specificity; restate the switcher's semantic colors. */
[data-theme=dark] #app .pf-switch-face { background: var(--term-surface); border-color: var(--term-border-strong); }
[data-theme=dark] #app .pf-switch-label { color: var(--term-text-muted); }
[data-theme=dark] #app .pf-kind { color: #a3a3a3; }
[data-theme=dark] #app .pf-kind[data-kind="webull_paper"] { color: #60a5fa; }
[data-theme=dark] #app .pf-kind[data-kind="linked_live"] { color: #f87171; }
[data-theme=dark] #app .pf-kind[data-kind="all"] { color: #93c5fd; }
[data-theme=dark] #app .pf-name, [data-theme=dark] #app .pf-value { color: var(--term-text); }
[data-theme=dark] #app .pf-day[data-trend="up"] { color: var(--term-pos); }
[data-theme=dark] #app .pf-day[data-trend="down"] { color: var(--term-neg); }
[data-theme=dark] #app .pf-day[data-trend="flat"] { color: var(--term-text-muted); }
[data-theme=dark] #app .pf-native option { background: #0a0a0a; color: #e5e5e5; }
</style>
