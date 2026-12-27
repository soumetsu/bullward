<script setup>
import { computed, ref } from 'vue'
import { buildRiskOverrides, formatRiskValue, fromDisplayRisk, riskDisplayLabel, riskFields, riskUnit, toDisplayRisk } from '../automationOptions'
import { MAX_THRESHOLD, MIN_THRESHOLD, THRESHOLD_EVENT, DEFAULT_THRESHOLD, readThreshold, writeThreshold } from '../welcomeBack'
import StrategyGateSettings from './StrategyGateSettings.vue'

const props = defineProps({
  defaults: { type: Object, default: () => ({}) },
  modelValue: { type: Object, default: () => ({}) },
  disabled: Boolean,
  loaded: Boolean,
  newsMode: { type: String, default: 'auto' },
  newsAvailable: Boolean,
  summary: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'update:newsMode', 'gate-saved'])

const groups = computed(() => riskFields(props.defaults))
const check = computed(() => buildRiskOverrides(props.modelValue, props.defaults))
const changed = computed(() => Object.keys(check.value.overrides).length + (props.newsMode === 'off' ? 1 : 0))

function value(key) {
  return key in props.modelValue ? props.modelValue[key] : props.defaults[key]
}
function set(key, next) {
  emit('update:modelValue', { ...props.modelValue, [key]: next })
}
// The drawer remembers whether it was left open, like the other disclosures.
const STORAGE = 'bullward-disclosure:desk-risk-thresholds'
const open = ref(false)
try { open.value = localStorage.getItem(STORAGE) === 'open' } catch { /* Storage may be disabled. */ }
function toggle(event) {
  if (event.target !== event.currentTarget) return
  open.value = event.currentTarget.open
  try { localStorage.setItem(STORAGE, open.value ? 'open' : 'closed') } catch { /* Keep the current view usable. */ }
}
const shown = field => toDisplayRisk(field.key, value(field.key), field.default)
const typed = (field, input) => set(field.key, fromDisplayRisk(field.key, input, field.default))
const welcomeThreshold = ref(readThreshold(globalThis.localStorage))
function saveWelcomeThreshold(input) {
  welcomeThreshold.value = writeThreshold(globalThis.localStorage, input.value)
  input.value = String(welcomeThreshold.value)
  window.dispatchEvent(new Event(THRESHOLD_EVENT))
}
function reset() {
  emit('update:modelValue', { ...props.defaults })
  emit('update:newsMode', 'auto')
}
</script>

<template>
  <details class="advanced-settings automation-disclosure" data-testid="automation-advanced" :open="open" @toggle="toggle">
    <summary><strong>Technical details &amp; advanced</strong>
      <small>{{ summary ? summary + ' · ' : '' }}{{ changed ? changed + ' changed from defaults' : 'Default thresholds' }}</small></summary>
    <slot />
    <h4 class="drawer-head">Risk thresholds</h4>
    <p v-if="!loaded">Thresholds are not available yet.</p>
    <template v-else>
      <p>Entry, sizing and exit limits. Only changed values are sent; the server may clamp them.</p>
      <fieldset v-for="group in groups" :key="group.name" :disabled="disabled" class="risk-group">
        <legend>{{ group.name }}</legend>
        <label v-for="field in group.fields" :key="field.key" :class="{ changed: field.key in check.overrides, invalid: check.errors[field.key] }">
          <span>{{ riskDisplayLabel(field.key, field.default) }}</span>
          <input v-if="field.type === 'boolean'" type="checkbox" :checked="value(field.key)"
                 :data-key="field.key" @change="set(field.key, $event.target.checked)">
          <!-- A converted unit is read on change, so a half-typed number is not rewritten under the cursor. -->
          <input v-else-if="riskUnit(field.key, field.default)" type="number" min="0" step="any" :value="shown(field)" :data-key="field.key"
                 :aria-invalid="!!check.errors[field.key]" @change="typed(field, $event.target.value)">
          <input v-else type="number" min="0" :step="field.step" :value="value(field.key)" :data-key="field.key"
                 :aria-invalid="!!check.errors[field.key]" @input="set(field.key, $event.target.value)">
          <small v-if="check.errors[field.key]" role="alert">{{ check.errors[field.key] }}</small>
          <small v-else>Default {{ formatRiskValue(field.key, field.default, field.default) }}</small>
        </label>
      </fieldset>
      <button type="button" :disabled="disabled || !changed && !Object.keys(check.errors).length" @click="reset">Reset to defaults</button>
    </template>
    <StrategyGateSettings :disabled="disabled" @saved="emit('gate-saved', $event)" />
    <fieldset class="risk-group" :disabled="disabled" data-testid="automation-news-mode">
      <legend>News</legend>
      <label :class="{ changed: newsMode === 'off' }">
        <span>News in AI decisions</span>
        <select :value="newsMode" @change="emit('update:newsMode', $event.target.value)">
          <option value="auto">Automatic</option>
          <option value="off">Off (price data only)</option>
        </select>
        <small v-if="newsMode === 'off'">News is off for this run.</small>
        <small v-else-if="newsAvailable">Default. Recent material headlines are included.</small>
        <small v-else>Default. News is not set up; decisions use price data only.</small>
      </label>
    </fieldset>
    <fieldset class="risk-group" data-testid="welcome-threshold">
      <legend>Welcome back</legend>
      <label :class="{ changed: welcomeThreshold !== DEFAULT_THRESHOLD }">
        <span>Away threshold (minutes)</span>
        <input type="number" :min="MIN_THRESHOLD" :max="MAX_THRESHOLD" step="5" :value="welcomeThreshold"
               @change="saveWelcomeThreshold($event.target)">
        <small>Default {{ DEFAULT_THRESHOLD }} · {{ MIN_THRESHOLD }}–{{ MAX_THRESHOLD }}. Saved in this browser. The automation summary opens after this long away.</small>
      </label>
    </fieldset>
  </details>
</template>

<style scoped>
.advanced-settings { margin-block:14px; padding:8px 12px; border:1px solid var(--term-border); border-radius:var(--term-radius); min-width:0; }
.advanced-settings summary { cursor:pointer; display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; font-size:13px; }
.advanced-settings summary small { margin:0; color:var(--term-text-muted); }
.advanced-settings > summary:focus-visible { outline:2px solid var(--term-accent); outline-offset:2px; }
#app .advanced-settings .drawer-head { margin:14px 0 6px; padding:10px 0 0; border:0; border-top:1px solid var(--term-border); background:none; font-size:13px; }
.risk-group { border:0; padding:0; margin:14px 0; display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,210px),1fr)); gap:12px 16px; min-width:0; }
.risk-group legend { font-size:11px; letter-spacing:1.4px; text-transform:uppercase; font-weight:700; color:var(--term-text-muted); margin-bottom:8px; }
.risk-group label { display:grid; gap:4px; align-content:start; font-size:13px; min-width:0; }
.risk-group label.changed span { font-weight:700; }
.risk-group label.changed span::after { content:' •'; color:var(--term-accent); }
.risk-group input[type=number], .risk-group select { box-sizing:border-box; width:100%; border:1px solid var(--term-border-strong); border-radius:var(--term-radius); padding:8px 10px; background:var(--term-surface); color:var(--term-text); font:inherit; font-variant-numeric:tabular-nums; }
.risk-group label.invalid input { border-color:var(--term-sell); }
.risk-group input[type=checkbox] { justify-self:start; width:18px; height:18px; }
.risk-group small { margin:0; }
</style>
