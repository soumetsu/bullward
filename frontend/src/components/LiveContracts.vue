<script setup>
// Choose one listed call or put of a stock, with its quote. Market data only: no account is part of these requests.
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { requestJson } from '../api'
import { contractLabel, contractParts } from '../contractLabel'
import { createRequestScope } from '../environment'
import { priceText } from '../liveAccounts'

const props = defineProps({ symbol: { type: String, required: true }, disabled: Boolean })
const contract = defineModel({ type: String, required: true })
const emit = defineEmits(['quote'])
const scope = createRequestScope()
const start = contractParts(contract.value)         // a ticket that is opened again keeps its contract
const data = ref(null), expiry = ref(start ? new Date(start.expiry).toISOString().slice(0, 10) : ''), kind = ref(start?.type === 'Put' ? 'PUT' : 'CALL'), error = ref(''), loading = ref(false)
const choices = computed(() => (data.value?.contracts ?? []).filter(row => row.kind === kind.value).toSorted((a, b) => a.strike - b.strike))
const listed = computed(() => !contract.value || choices.value.some(row => row.symbol === contract.value))
const chosen = computed(() => data.value?.contracts.find(row => row.symbol === contract.value) ?? null)
const dates = computed(() => [...new Set([...(data.value?.dates ?? []), data.value?.expiry].filter(Boolean))].sort())

async function load() {
  scope.next()
  loading.value = true
  error.value = ''
  const query = new URLSearchParams({ symbol: props.symbol, count: '20', ...(expiry.value && { expiry: expiry.value }) })
  if (await scope.run(signal => requestJson('/api/options?' + query, { signal }), result => { data.value = result; expiry.value = result.expiry },
    cause => { data.value = null; error.value = cause.message })) loading.value = false
}
function change() { contract.value = ''; load() }
watch(kind, () => { contract.value = '' })
watch(chosen, row => emit('quote', row))
load()
const timer = setInterval(() => { if (!document.hidden && !loading.value && !props.disabled) load() }, 30_000)
onBeforeUnmount(() => { clearInterval(timer); scope.dispose() })
</script>

<template>
  <div class="term-fields-grid term-field-full live-contracts">
    <label class="term-field">Expires<select v-model="expiry" :disabled="disabled || !dates.length" @change="change"><option v-for="day in dates" :key="day" :value="day">{{ day }}</option></select></label>
    <label class="term-field">Call or put<select v-model="kind" :disabled="disabled"><option value="CALL">Call</option><option value="PUT">Put</option></select></label>
    <label class="term-field term-field-full">Contract
      <select v-model="contract" :disabled="disabled || (!choices.length && listed)"><option value="">{{ loading ? 'Loading contracts…' : choices.length ? 'Choose a strike' : 'No contracts' }}</option>
        <option v-if="!listed" :value="contract">{{ contractLabel(contract) }} · no current quote</option>
        <option v-for="row in choices" :key="row.symbol" :value="row.symbol">${{ row.strike }} · bid {{ priceText(row.bid) }} · ask {{ priceText(row.ask) }}</option></select></label>
    <p v-if="error" class="live-hint term-field-full">{{ error }} <button type="button" class="quiet" :disabled="disabled" @click="load">Retry</button></p>
  </div>
</template>
