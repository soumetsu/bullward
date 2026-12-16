<script setup>
import { computed } from 'vue'
import { buildRiskOverrides, fractionHint, riskFields } from '../automationOptions'

const props = defineProps({
  defaults: { type: Object, default: () => ({}) },
  modelValue: { type: Object, default: () => ({}) },
  disabled: Boolean,
  loaded: Boolean,
})
const emit = defineEmits(['update:modelValue'])

const groups = computed(() => riskFields(props.defaults))
const check = computed(() => buildRiskOverrides(props.modelValue, props.defaults))
const changed = computed(() => Object.keys(check.value.overrides).length)

function value(key) {
  return key in props.modelValue ? props.modelValue[key] : props.defaults[key]
}
function set(key, next) {
  emit('update:modelValue', { ...props.modelValue, [key]: next })
}
function reset() {
  emit('update:modelValue', { ...props.defaults })
}
</script>

<template>
  <details class="advanced-settings" data-testid="automation-advanced">
    <summary><strong>Advanced settings</strong>
      <small>{{ changed ? changed + ' changed from defaults' : 'Backend defaults' }}</small></summary>
    <p v-if="!loaded">Risk thresholds are unavailable until the backend publishes automation options.</p>
    <template v-else>
      <p>Thresholds the backend engine uses for entry gates, sizing and exits. Only changed values are sent. The server validates and may clamp them.</p>
      <fieldset v-for="group in groups" :key="group.name" :disabled="disabled" class="risk-group">
        <legend>{{ group.name }}</legend>
        <label v-for="field in group.fields" :key="field.key" :class="{ changed: field.key in check.overrides, invalid: check.errors[field.key] }">
          <span>{{ field.label }}</span>
          <input v-if="field.type === 'boolean'" type="checkbox" :checked="value(field.key)"
                 :data-key="field.key" @change="set(field.key, $event.target.checked)">
          <input v-else type="number" min="0" :step="field.step" :value="value(field.key)" :data-key="field.key"
                 :aria-invalid="!!check.errors[field.key]" @input="set(field.key, $event.target.value)">
          <small v-if="check.errors[field.key]" role="alert">{{ check.errors[field.key] }}</small>
          <small v-else>Default {{ field.type === 'boolean' ? (field.default ? 'on' : 'off') : field.default }}<template v-if="field.fraction"> · {{ fractionHint(value(field.key)) }}</template></small>
        </label>
      </fieldset>
      <button type="button" :disabled="disabled || !changed && !Object.keys(check.errors).length" @click="reset">Reset to defaults</button>
    </template>
  </details>
</template>

<style scoped>
.advanced-settings { margin-block:14px; padding:12px 14px; border:1px solid #dfe6df; border-radius:8px; }
.advanced-settings summary { cursor:pointer; display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; }
.advanced-settings summary small { margin:0; }
.risk-group { border:0; padding:0; margin:14px 0; display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:12px 16px; }
.risk-group legend { font-size:11px; letter-spacing:1.4px; text-transform:uppercase; font-weight:700; color:#748279; margin-bottom:8px; }
.risk-group label { display:grid; gap:4px; align-content:start; font-size:13px; }
.risk-group label.changed span { font-weight:700; }
.risk-group label.changed span::after { content:' •'; color:#286b55; }
.risk-group input[type=number] { width:100%; border:1px solid #d3ded5; border-radius:6px; padding:8px 10px; background:#f8faf7; color:#284c3f; font:inherit; font-variant-numeric:tabular-nums; }
.risk-group label.invalid input { border-color:#b91c1c; }
.risk-group input[type=checkbox] { justify-self:start; width:18px; height:18px; }
.risk-group small { margin:0; }
</style>
