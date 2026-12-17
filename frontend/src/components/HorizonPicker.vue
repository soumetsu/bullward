<script setup>
import { computed } from 'vue'
import { DEFAULT_HORIZON, HORIZON_LIST } from '../horizons'

const props = defineProps({
  modelValue: { type: String, default: 'intraday' },
  disabled: Boolean,
  label: { type: String, default: 'Trading horizon' },
  // The Analyzer adds Long-term; automation keeps the three trading horizons.
  options: { type: Array, default: () => HORIZON_LIST },
})
const emit = defineEmits(['update:modelValue'])
const current = computed(() => {
  const key = typeof props.modelValue === 'string' ? props.modelValue.trim().toLowerCase() : ''
  return props.options.some(item => item.id === key) ? key : DEFAULT_HORIZON
})

function select(id) {
  if (props.disabled || !props.options.some(item => item.id === id)) return
  emit('update:modelValue', id)
}
</script>

<template>
  <fieldset class="horizon-picker" :disabled="disabled" data-testid="horizon-picker">
    <legend>{{ label }}</legend>
    <div class="horizon-options" role="group" :aria-label="label">
      <button
        v-for="item in options"
        :key="item.id"
        type="button"
        class="horizon-option"
        :class="{ active: current === item.id }"
        :aria-pressed="current === item.id"
        :data-horizon="item.id"
        :disabled="disabled"
        @click="select(item.id)"
      >
        <span class="horizon-head">
          <strong>{{ item.label }}</strong>
          <span class="horizon-interval">{{ item.intervalText }}</span>
        </span>
        <small class="horizon-desc">{{ item.description }}</small>
      </button>
    </div>
  </fieldset>
</template>

<style scoped>
.horizon-picker {
  border: 0;
  padding: 0;
  margin: 0 0 14px;
}
.horizon-picker legend {
  font-size: 11px;
  letter-spacing: 1.4px;
  text-transform: uppercase;
  font-weight: 700;
  color: #748279;
  margin-bottom: 8px;
}
.horizon-options {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.horizon-option {
  display: grid;
  gap: 4px;
  text-align: left;
  padding: 10px 12px;
  border: 1px solid #d3ded5;
  border-radius: 8px;
  background: #f8faf7;
  color: #233b33;
  font-weight: 400;
}
.horizon-option:hover:enabled {
  background: #edf4ef;
  border-color: #94b5a4;
}
.horizon-option.active {
  background: #e7f3eb;
  border-color: #245640;
  box-shadow: inset 0 0 0 1px #245640;
}
.horizon-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.horizon-head strong {
  font-size: 14px;
  font-weight: 700;
}
.horizon-interval {
  font-size: 11px;
  font-weight: 600;
  color: #4b6559;
  font-variant-numeric: tabular-nums;
}
.horizon-desc {
  display: block;
  font-size: 12px;
  line-height: 1.35;
  color: #536a5e;
}
@media (max-width: 720px) {
  .horizon-options {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
