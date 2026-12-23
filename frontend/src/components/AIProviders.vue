<script setup>
import { onMounted, ref } from 'vue'
import { putJson, requestJson } from '../api'
import { DATA_DISCLOSURE, breakerText, deepseekHealthLine, fallbackChoices, providerName, spendLine, usd } from '../aiProviders'

const state = ref(null)
const health = ref(null)
const healthPending = ref(true)
const scanner = ref(null)
const interval = ref(5)
const error = ref('')
const saving = ref('')
const cap = ref('')

function apply(data) {
  state.value = data
  cap.value = data.cap.daily_usd
}

async function load() {
  try {
    const [providers, scan] = await Promise.all([requestJson('/api/ai/providers'), requestJson('/api/ai/scanner/settings')])
    apply(providers)
    scanner.value = scan
    interval.value = scan.minutes
  } catch (cause) { error.value = cause.message }
}

async function loadHealth() {
  healthPending.value = true
  try { health.value = await requestJson('/api/ai/providers/health') } catch { health.value = null }
  finally { healthPending.value = false }
}

async function changeScanner(body) {
  if (saving.value) return
  saving.value = 'scanner'
  error.value = ''
  try {
    scanner.value = await putJson('/api/ai/scanner/settings', body)
    interval.value = scanner.value.minutes
  } catch (cause) { error.value = cause.message }
  finally { saving.value = '' }
}
async function change(body, key) {
  if (saving.value) return
  saving.value = key
  error.value = ''
  try { apply(await putJson('/api/ai/providers', body)) } catch (cause) { error.value = cause.message } finally { saving.value = '' }
}

function setProvider(task, provider) {
  // A fallback equal to the new primary would never run; switch it to the other provider.
  const fallback = task.fallback === provider ? (provider === 'deepseek' ? 'openai' : 'deepseek') : undefined
  change({ task: task.task, provider, ...(fallback ? { fallback } : {}) }, task.task)
}

function saveCap() {
  const value = Number(cap.value)
  if (!Number.isFinite(value) || value < 0) { error.value = 'Enter a daily cap of 0 USD or more.'; return }
  change({ daily_cap_usd: value }, 'cap')
}

onMounted(() => { load(); loadHealth() })
</script>

<template>
  <section class="panel tool-panel ai-providers" aria-labelledby="ai-providers-heading" data-testid="ai-providers">
    <header class="ai-providers-head">
      <div>
        <p class="eyebrow">AI PROVIDERS</p>
        <h2 id="ai-providers-heading">Tier-2 routing</h2>
      </div>
      <button type="button" :disabled="Boolean(saving)" @click="load(); loadHealth()">Refresh</button>
    </header>
    <p class="ai-health" data-testid="ai-health" :data-ready="health?.deepseek?.balance?.is_available ? 'true' : 'false'">
      {{ deepseekHealthLine(health, healthPending) }} · OpenAI
      {{ healthPending ? 'checking…' : !health?.openai ? 'status unavailable' : health.openai.configured ? 'key set' : 'key missing' }}
    </p>
    <p class="ai-data-note" data-testid="ai-data-note">{{ DATA_DISCLOSURE }}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="state">
      <div class="ai-table-wrap">
        <table class="ai-table">
          <thead>
            <tr><th scope="col">Task</th><th scope="col">Provider</th><th scope="col">Fallback</th>
              <th scope="col">Today</th><th scope="col">Breaker (primary)</th></tr>
          </thead>
          <tbody>
            <tr v-for="task in state.tasks" :key="task.task" :data-task="task.task">
              <th scope="row">{{ task.label }}<small>{{ task.models[task.provider] }}</small></th>
              <td>
                <select :aria-label="task.label + ' provider'" :value="task.provider" :disabled="Boolean(saving) || task.locked || task.task === 'rapid_scan'"
                        @change="setProvider(task, $event.target.value)">
                  <option value="deepseek">DeepSeek</option>
                  <option value="openai">OpenAI</option>
                </select>
              </td>
              <td>
                <select :aria-label="task.label + ' fallback'" :value="task.fallback" :disabled="Boolean(saving) || task.locked || task.task === 'rapid_scan'"
                        @change="change({ task: task.task, fallback: $event.target.value }, task.task)">
                  <option v-for="choice in fallbackChoices(task.provider)" :key="choice" :value="choice">{{ providerName(choice) }}</option>
                </select>
              </td>
              <td class="num">{{ task.usage.calls }} calls · {{ usd(task.usage.est_cost_usd) }}<small v-if="task.usage.fallbacks || task.usage.errors">{{ task.usage.fallbacks }} fallback · {{ task.usage.errors }} error</small></td>
              <td :data-open="state.providers[task.provider]?.breaker.open ? 'true' : 'false'">{{ breakerText(state.providers[task.provider]?.breaker) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <form class="ai-cap" @submit.prevent="saveCap">
        <label>Daily cap (USD) <input v-model="cap" type="number" min="0" max="1000" step="0.5" :disabled="Boolean(saving)"></label>
        <button :disabled="Boolean(saving)">Save cap</button>
        <span class="ai-spend" :data-reached="state.cap.reached ? 'true' : 'false'">{{ spendLine(state.cap) }}</span>
        <small v-if="state.cap.settled_after_restart_usd > 0" class="ai-settled" data-testid="ai-settled">
          Includes {{ usd(state.cap.settled_after_restart_usd) }} reserved by calls a restart interrupted (counted at their reserved cost).</small>
      </form>
      <form v-if="scanner" class="ai-cap" data-testid="scanner-settings" @submit.prevent="changeScanner({ minutes: Number(interval) })">
        <label><input type="checkbox" :checked="scanner.enabled" :disabled="Boolean(saving)"
                      @change="changeScanner({ enabled: $event.target.checked })"> Watchlist scanner</label>
        <label>Interval (minutes) <input v-model.number="interval" type="number" min="2" max="30" required></label>
        <button :disabled="Boolean(saving)">Save interval</button>
        <span class="ai-spend">Up to {{ Math.ceil(scanner.calls_per_hour) }} calls/h per profile ·
          {{ usd(scanner.estimated_day_usd) }}/session estimated ·
          {{ usd(state.tasks.find(task => task.task === 'rapid_scan')?.usage.est_cost_usd) }} today</span>
      </form>
      <p class="ai-note">DeepSeek takes the cheap, frequent checks and can only veto, rank or explain. OpenAI keeps the trading
        decision, the strategy recommender and the Analyzer. At the cap, routed calls use their deterministic fallback until
        00:00 UTC. Costs are estimates from token usage; confirm prices on the provider pricing pages.</p>
    </template>
  </section>
</template>

<style>
.ai-providers { margin-top: 18px; }
.ai-providers-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 8px; }
.ai-providers-head h2 { margin: 0; }
.ai-health { margin: 0 0 10px; padding: 6px 10px; border-left: 3px solid var(--term-warn-border); background: var(--term-warn-soft); font: 12.5px/1.45 var(--term-mono); }
.ai-health[data-ready="true"] { border-left-color: var(--term-pos); background: transparent; }
.ai-table-wrap { overflow-x: auto; border: 1px solid var(--term-border); border-radius: var(--term-radius); }
.ai-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
.ai-table th, .ai-table td { padding: 6px 10px; border-bottom: 1px solid var(--term-border); text-align: left; vertical-align: middle; }
.ai-table thead th { font: 700 10.5px/1.5 var(--term-mono); letter-spacing: .06em; text-transform: uppercase; color: var(--term-text-muted); }
.ai-table tbody th { font-weight: 600; }
.ai-table small { display: block; font: 11px/1.4 var(--term-mono); color: var(--term-text-muted); font-weight: 400; }
.ai-table .num { font-family: var(--term-mono); white-space: nowrap; }
.ai-table td[data-open="true"] { color: var(--term-neg); font-family: var(--term-mono); }
.ai-table td[data-open="false"] { font-family: var(--term-mono); color: var(--term-text-muted); }
.ai-table select { font: 12px var(--term-mono); padding: 2px 4px; }
.ai-cap { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 12px 0 6px; font-size: 13px; }
.ai-cap input { width: 7rem; margin-left: 6px; font-family: var(--term-mono); }
.ai-settled { flex-basis: 100%; opacity: 0.8; }
.ai-spend { font: 12.5px var(--term-mono); }
.ai-spend[data-reached="true"] { color: var(--term-neg); font-weight: 700; }
.ai-data-note { margin: 0 0 10px; font-size: 12px; line-height: 1.45; color: var(--term-text-muted); }
.ai-note { margin: 0; font-size: 12px; line-height: 1.45; color: var(--term-text-muted); }
</style>
