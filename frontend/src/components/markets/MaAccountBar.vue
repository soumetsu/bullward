<script setup>
import { ref } from 'vue'
import { postJson } from '../../api'
import { formatUsd } from '../../markets'

const props = defineProps({
  assetClass: { type: String, required: true },
  assetLabel: { type: String, required: true },
  profile: { type: Object, required: true },
  accounts: { type: Array, default: () => [] },
  selectedId: { type: String, default: '' },
  margined: Boolean,
})
const emit = defineEmits(['select', 'changed'])

const creating = ref(false)
const funding = ref(false)
const busy = ref(false)
const error = ref('')
const newName = ref('')
const newCash = ref(25000)
const newLev = ref(props.margined ? 10 : 1)
const fundAmount = ref(5000)

async function createAccount() {
  error.value = ''
  if (!newName.value.trim()) { error.value = 'Enter an account name.'; return }
  busy.value = true
  try {
    const created = await postJson(`/api/markets/${props.assetClass}/accounts`, {
      profile_id: props.profile.id,
      name: newName.value.trim(),
      starting_cash: Number(newCash.value),
      leverage_limit: props.margined ? Number(newLev.value) : 1,
    })
    creating.value = false
    newName.value = ''
    emit('changed', created.id)
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

async function addCash() {
  if (!props.selectedId) return
  error.value = ''
  busy.value = true
  try {
    await postJson(`/api/markets/accounts/${encodeURIComponent(props.selectedId)}/contribute`, {
      amount: Number(fundAmount.value),
      request_id: crypto.randomUUID(),
    })
    funding.value = false
    emit('changed', props.selectedId)
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="panel ma-account-bar" data-testid="ma-account-bar">
    <div class="bar-row">
      <div class="bar-pick">
        <label>
          <span>{{ assetLabel }} paper account</span>
          <select :value="selectedId" :disabled="!accounts.length" @change="emit('select', $event.target.value)">
            <option v-if="!accounts.length" value="">No account yet — create one</option>
            <option v-for="acc in accounts" :key="acc.id" :value="acc.id">
              {{ acc.symbol }} {{ acc.name }} · {{ formatUsd(acc.equity) }} ({{ acc.total_pnl_pct >= 0 ? '+' : '' }}{{ acc.total_pnl_pct }}%)
              {{ acc.automation ? (acc.automation.paused_at ? ' · ❚❚ PAUSED' : ' · ▶ AUTO') : '' }}
            </option>
          </select>
        </label>
        <span class="kind-pill" title="Dedicated local paper simulation account; linked broker/exchange accounts are kept separate">
          Local Paper
        </span>
      </div>
      <div class="bar-actions">
        <button type="button" @click="creating = !creating; funding = false">{{ creating ? 'Close' : '+ New paper account' }}</button>
        <button v-if="selectedId" type="button" @click="funding = !funding; creating = false">+ Add paper cash</button>
      </div>
    </div>

    <p v-if="error" class="bar-err" role="alert">{{ error }}</p>

    <form v-if="creating" class="bar-form" @submit.prevent="createAccount">
      <label><span>Account name</span><input v-model="newName" type="text" :placeholder="assetLabel + ' Paper 1'" required></label>
      <label><span>Starting cash ($)</span><input v-model.number="newCash" type="number" min="100" step="500" required></label>
      <label v-if="margined"><span>Max leverage (×)</span><input v-model.number="newLev" type="number" min="1" max="50" step="1"></label>
      <button type="submit" class="primary-action" :disabled="busy">{{ busy ? 'Creating…' : 'Create account' }}</button>
    </form>

    <form v-if="funding" class="bar-form" @submit.prevent="addCash">
      <label><span>Simulated cash top-up ($)</span><input v-model.number="fundAmount" type="number" min="10" step="100" required></label>
      <button type="submit" class="primary-action" :disabled="busy">{{ busy ? 'Adding…' : 'Add cash' }}</button>
    </form>
  </section>
</template>

<style scoped>
.ma-account-bar { display: grid; gap: 10px; padding: 10px 12px; }
.bar-row { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: end; gap: 10px; }
.bar-pick { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; }
.bar-pick label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.bar-pick select { min-width: 260px; }
.kind-pill { padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 700; border: 1px solid var(--term-border-strong, #cbd5e1); color: var(--term-text-muted, #475569); }
.bar-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.bar-form { display: flex; flex-wrap: wrap; align-items: end; gap: 10px; padding-top: 8px; border-top: 1px solid var(--term-border, #e2e8f0); }
.bar-form label { display: grid; gap: 3px; font-size: 12px; }
.bar-err { margin: 0; color: #dc2626; font-size: 12.5px; }
</style>
