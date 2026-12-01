<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'

const props = defineProps({
  rows: { type: Array, required: true }, interval: { type: String, required: true }, sample: Boolean, lockWindows: Boolean,
})
const emit = defineEmits(['result', 'windows'])
const catalog = ref(null)
const shortInput = ref(2)
const longInput = ref(3)
const pair = ref({ short: 2, long: 3 })
const name = ref('')
const kind = ref('')
const windowInput = ref(2)
const editing = ref(null)
const pairError = ref('')
const saveError = ref('')
const calculationError = ref('')
const saving = ref(false)
const completed = ref(null)
const byType = computed(() => new Map(catalog.value?.types.map(item => [item.type, item])))
const windowSetting = computed(() => byType.value.get(kind.value)?.settings.window)
let pending
const positiveInteger = (value) => Number.isSafeInteger(value) && value > 0

function chooseType() {
  windowInput.value = windowSetting.value?.default ?? null
  saveError.value = ''
}

function guidance(type, length) {
  const guide = byType.value.get(type)?.guidance
  if (!guide) return ''
  if (type === 'vwap' && props.interval === '1d') {
    return 'Session VWAP is unavailable on daily candles. Choose 1m, 5m or 15m to inspect one trading session.'
  }
  const intervals = guide.intervals.join(', ')
  const fit = guide.intervals.includes(props.interval)
    ? `Your ${props.interval} chart fits this use. Suggested intervals: ${intervals}.`
    : `On this ${props.interval} chart, consider using ${intervals} for this reading.`
  const advice = [guide.use, fit]
  if (type === 'vwap') {
    advice.push('Use closed bars with volume. Missing coverage is marked partial in the inspector.')
    if (props.rows[0]?.timestamp.slice(0, 10) !== props.rows.at(-1)?.timestamp.slice(0, 10)) {
      advice.push('This chart spans sessions. Read each session separately.')
    }
  } else {
    const minimum = type === 'macd' ? 34 : type === 'rsi' ? length + 1 : length
    if (type === 'macd') advice.push('MACD starts at 26 closes. Signal and histogram start at 34.')
    if (positiveInteger(length) || type === 'macd') {
      if (type !== 'macd') advice.push(`Requires ${minimum} completed candles.`)
      if (completed.value !== null && completed.value < minimum) advice.push(`Warming up · ${completed.value} of ${minimum} closed.`)
    }
  }
  return advice.join(' ')
}

function applyWindows() {
  if (!positiveInteger(shortInput.value) || !positiveInteger(longInput.value) || shortInput.value >= longInput.value) {
    pairError.value = 'Use positive whole numbers with the short window smaller than the long window.'
    return
  }
  pairError.value = ''
  pair.value = { short: shortInput.value, long: longInput.value }
  emit('windows', pair.value)
}

async function save() {
  saveError.value = ''
  if (windowSetting.value && !positiveInteger(windowInput.value)) {
    saveError.value = 'The indicator window must be a positive whole number.'
    return
  }
  if (!name.value.trim()) {
    saveError.value = 'Enter a name for the indicator.'
    return
  }
  saving.value = true
  try {
    const settings = windowSetting.value ? { window: windowInput.value } : {}
    const configured = editing.value
      ? await requestJson(`/api/indicators/${editing.value}`, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(settings),
        })
      : await postJson('/api/indicators', { name: name.value, type: kind.value, settings })
    catalog.value = { ...catalog.value, configured }
    clearEditor()
  } catch (error) {
    saveError.value = error.message
  } finally {
    saving.value = false
  }
}

function editWindow(item) {
  editing.value = item.id
  name.value = item.name
  kind.value = item.type
  windowInput.value = item.settings.window
  saveError.value = ''
}

function clearEditor() {
  editing.value = null
  name.value = ''
  saveError.value = ''
}

async function calculate() {
  pending?.abort()
  if (!props.rows.length) {
    completed.value = 0
    emit('result', { series: [], crossovers: [] })
    return
  }
  const request = new AbortController()
  pending = request
  calculationError.value = ''
  try {
    const result = await postJson('/api/indicators/calculate', {
      ...pair.value, interval: props.interval,
      candles: props.rows.map(({ timestamp, close, high, low, volume, ended, observed_minutes, expected_minutes }) =>
        ({ timestamp, close, high, low, volume, ended: props.sample || ended, observed_minutes, expected_minutes })),
    }, request.signal)
    if (!request.signal.aborted) {
      completed.value = result.completed
      emit('result', result)
    }
  } catch (error) {
    if (!request.signal.aborted) {
      completed.value = null
      emit('result', { series: [], crossovers: [] })
      calculationError.value = error.message
    }
  }
}

onMounted(async () => {
  try {
    catalog.value = await requestJson('/api/indicators')
    kind.value = catalog.value.types[0]?.type ?? ''
    chooseType()
  } catch (error) {
    saveError.value = error.message
  }
})
watch([() => props.rows, () => props.interval, pair, catalog], calculate, { immediate: true })
onBeforeUnmount(() => pending?.abort())
</script>

<template>
  <section class="panel tool-panel" aria-labelledby="indicator-heading">
    <h2 id="indicator-heading">Indicators</h2>
    <form class="tool-form" @submit.prevent="applyWindows" novalidate>
      <label>Short SMA window <input v-model.number="shortInput" type="number" min="1" step="1"></label>
      <label>Long SMA window <input v-model.number="longInput" type="number" min="2" step="1"></label>
      <button :disabled="lockWindows">Apply SMA windows</button>
    </form>
    <p v-if="pairError" role="alert">{{ pairError }}</p>
    <p v-if="calculationError" role="alert">{{ calculationError }}</p>
    <form v-if="catalog" class="tool-form" @submit.prevent="save" novalidate>
      <label>Indicator type <select v-model="kind" :disabled="editing !== null" @change="chooseType">
        <option v-for="item in catalog.types" :key="item.type" :value="item.type">{{ item.label }}</option>
      </select></label>
      <label>Indicator name <input v-model="name" maxlength="64" :disabled="editing !== null"></label>
      <label v-if="windowSetting">Indicator window <input v-model.number="windowInput" type="number" min="1" step="1"></label>
      <button :disabled="saving">{{ editing ? 'Save window' : 'Add indicator' }}</button>
      <button v-if="editing" type="button" :disabled="saving" @click="clearEditor">Cancel edit</button>
    </form>
    <p v-if="byType.get(kind)?.guidance" class="indicator-guidance" role="status">{{ guidance(kind, windowInput) }}</p>
    <p v-if="saveError" role="alert">{{ saveError }}</p>
    <ul v-if="catalog?.configured.length" class="saved-indicators" aria-label="Saved indicators">
      <li v-for="item in catalog.configured" :key="item.id">
        <strong>{{ item.name }}</strong> · {{ byType.get(item.type)?.label }}
        {{ item.settings.window ? '· ' + item.settings.window + ' candles' : item.type === 'macd' ? '· 12/26/9' : '· regular session' }}
        <button v-if="item.settings.window" type="button" class="quiet" :disabled="saving" :aria-label="`Edit window for ${item.name}`" @click="editWindow(item)">Edit window</button>
        <p v-if="byType.get(item.type)?.guidance" class="indicator-guidance">{{ guidance(item.type, item.settings.window) }}</p>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.indicator-guidance { color: #355449; line-height: 1.5; max-width: 80ch; margin: .5rem 0; }
</style>
