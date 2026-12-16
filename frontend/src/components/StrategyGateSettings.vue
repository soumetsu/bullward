<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { fractionHint } from '../automationOptions'
import {
  DEFAULT_PASS_BAR,
  DEFAULT_TAX_RATE,
  GATE_FIELDS,
  fetchStrategyGate,
  isStrategyGateDefault,
  saveStrategyGate,
  unavailableStrategyGate,
  validateStrategyGate,
} from '../horizons'

const props = defineProps({
  disabled: Boolean,
})
const emit = defineEmits(['saved'])

const loading = ref(true)
const saving = ref(false)
const gate = ref(unavailableStrategyGate())
const draft = ref({ ...DEFAULT_PASS_BAR, tax_rate: DEFAULT_TAX_RATE })
const statusMessage = ref('')
const errorMessage = ref('')

let pending = null

const validation = computed(() => validateStrategyGate(draft.value))
const isAtDefaults = computed(() => isStrategyGateDefault(draft.value, gate.value.defaults))
const isDirty = computed(() =>
  GATE_FIELDS.some(({ key }) => Number(draft.value[key]) !== Number(gate.value.values[key])),
)

async function load() {
  pending?.abort()
  const controller = new AbortController()
  pending = controller
  loading.value = true
  try {
    const next = await fetchStrategyGate(globalThis.fetch, { signal: controller.signal })
    if (controller.signal.aborted) return
    gate.value = next
    draft.value = { ...next.values }
    errorMessage.value = ''
  } catch (cause) {
    if (cause?.name !== 'AbortError') {
      gate.value = unavailableStrategyGate()
    }
  } finally {
    if (pending === controller) {
      pending = null
      loading.value = false
    }
  }
}

function setField(key, rawValue) {
  statusMessage.value = ''
  errorMessage.value = ''
  draft.value = { ...draft.value, [key]: rawValue }
}

async function save() {
  if (saving.value || props.disabled || !gate.value.available) return
  statusMessage.value = ''
  errorMessage.value = ''
  if (!validation.value.valid) {
    errorMessage.value = 'Fix invalid pass-bar values before saving.'
    return
  }
  saving.value = true
  try {
    const result = await saveStrategyGate(draft.value)
    if (!result.ok) {
      errorMessage.value = result.error || 'Could not save pass bar.'
      if (result.unavailable) gate.value = unavailableStrategyGate(result.error)
      return
    }
    gate.value = result.gate
    draft.value = { ...result.gate.values }
    statusMessage.value = 'Pass bar and tax rate saved.'
    emit('saved', result.gate)
  } finally {
    saving.value = false
  }
}

async function resetDefaults() {
  if (saving.value || props.disabled) return
  statusMessage.value = ''
  errorMessage.value = ''
  draft.value = { ...gate.value.defaults }
  if (!gate.value.available) return
  saving.value = true
  try {
    const result = await saveStrategyGate(draft.value)
    if (!result.ok) {
      errorMessage.value = result.error || 'Could not reset pass bar.'
      return
    }
    gate.value = result.gate
    draft.value = { ...result.gate.values }
    statusMessage.value = 'Pass bar reset to defaults.'
    emit('saved', result.gate)
  } finally {
    saving.value = false
  }
}

onMounted(() => { load() })
onBeforeUnmount(() => { pending?.abort() })
</script>

<template>
  <fieldset class="risk-group strategy-gate-group" :disabled="disabled || saving" data-testid="strategy-gate-settings">
    <legend>Strategy validation bar &amp; tax</legend>
    <p v-if="loading" class="gate-note">Loading validation pass bar…</p>
    <p v-else-if="!gate.available" class="gate-note" data-testid="strategy-gate-unavailable">
      {{ gate.unavailableReason }} Defaults shown below will apply once the backend gate endpoint is enabled.
    </p>
    <p v-else class="gate-note">
      Strategies must pass every bar below (plus net P&amp;L after tax &gt; 0) to be recommended. Tax is flat on positive net gain.
    </p>
    <label
      v-for="field in GATE_FIELDS"
      :key="field.key"
      :class="{
        changed: Number(draft[field.key]) !== Number(gate.defaults[field.key]),
        invalid: Boolean(validation.errors[field.key]),
      }"
    >
      <span>{{ field.label }}</span>
      <input
        type="number"
        :min="field.min"
        :max="field.max"
        :step="field.step"
        :value="draft[field.key]"
        :data-gate-key="field.key"
        :disabled="disabled || saving || !gate.available"
        :aria-invalid="Boolean(validation.errors[field.key])"
        @input="setField(field.key, $event.target.value)"
      >
      <small v-if="validation.errors[field.key]" role="alert">{{ validation.errors[field.key] }}</small>
      <small v-else>
        Default {{ gate.defaults[field.key] }}<template v-if="field.fraction"> · {{ fractionHint(draft[field.key]) }}</template>
      </small>
    </label>
    <div class="gate-actions">
      <button
        type="button"
        class="primary-action"
        :disabled="disabled || saving || !gate.available || !validation.valid || !isDirty"
        data-testid="strategy-gate-save"
        @click="save"
      >
        {{ saving ? 'Saving…' : 'Save pass bar' }}
      </button>
      <button
        type="button"
        :disabled="disabled || saving || !gate.available || (isAtDefaults && validation.valid)"
        data-testid="strategy-gate-reset"
        @click="resetDefaults"
      >
        Reset to defaults
      </button>
      <small v-if="statusMessage" class="gate-status" role="status">{{ statusMessage }}</small>
      <small v-if="errorMessage" class="gate-error" role="alert">{{ errorMessage }}</small>
    </div>
  </fieldset>
</template>

<style scoped>
.strategy-gate-group {
  border: 0;
  border-top: 1px solid #dfe6df;
  padding: 14px 0 0;
  margin: 14px 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 12px 16px;
}
.strategy-gate-group legend {
  font-size: 11px;
  letter-spacing: 1.4px;
  text-transform: uppercase;
  font-weight: 700;
  color: #748279;
  margin-bottom: 8px;
}
.gate-note {
  grid-column: 1 / -1;
  margin: 0;
  font-size: 13px;
  color: #536a5e;
}
.strategy-gate-group label {
  display: grid;
  gap: 4px;
  align-content: start;
  font-size: 13px;
}
.strategy-gate-group label.changed span {
  font-weight: 700;
}
.strategy-gate-group label.changed span::after {
  content: ' •';
  color: #286b55;
}
.strategy-gate-group input[type=number] {
  width: 100%;
  border: 1px solid #d3ded5;
  border-radius: 6px;
  padding: 8px 10px;
  background: #f8faf7;
  color: #284c3f;
  font: inherit;
  font-variant-numeric: tabular-nums;
}
.strategy-gate-group label.invalid input {
  border-color: #b91c1c;
}
.strategy-gate-group small {
  margin: 0;
}
.gate-actions {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
}
.gate-status {
  color: #15803d;
  font-weight: 600;
}
.gate-error {
  color: #b91c1c;
  font-weight: 600;
}
</style>
