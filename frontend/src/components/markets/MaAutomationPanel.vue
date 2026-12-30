<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { postJson } from '../../api'
import { formatUsd } from '../../markets'

const props = defineProps({
  assetClass: { type: String, required: true },
  accountId: { type: String, default: '' },
  strategies: { type: Array, default: () => [] },
  availableSymbols: { type: Array, default: () => [] },
  run: { type: Object, default: null },
  positions: { type: Array, default: () => [] },
  closedPositions: { type: Array, default: () => [] },
})
const emit = defineEmits(['changed'])

const busy = ref(false)
const error = ref('')
const form = reactive({
  strategy: '',
  risk_level: 'balanced',
  interval: '15m',
  symbols: [],
  ai_review: false,
  max_margin_utilization_pct: 50,
  kelly_fraction: 0.25,
})

watch(() => props.strategies, list => {
  if (list?.length && !form.strategy) {
    form.strategy = (list.find(s => s.default) || list[0]).id
  }
}, { immediate: true })

watch(() => props.availableSymbols, list => {
  if (list?.length && !form.symbols.length && props.assetClass !== 'events') {
    form.symbols = list.slice(0, 4)
  }
}, { immediate: true })

const activeStrat = computed(() => props.strategies.find(s => s.id === form.strategy) ?? null)

function toggleSym(sym) {
  if (form.symbols.includes(sym)) form.symbols = form.symbols.filter(s => s !== sym)
  else form.symbols = [...form.symbols, sym]
}

async function start() {
  if (!props.accountId) { error.value = 'Create or select a paper account first.'; return }
  error.value = ''
  busy.value = true
  try {
    await postJson(`/api/markets/accounts/${encodeURIComponent(props.accountId)}/automation`, {
      strategy: form.strategy,
      risk_level: form.risk_level,
      interval: form.interval,
      symbols: form.symbols,
      config: {
        ai_review: form.ai_review,
        max_margin_utilization_pct: form.max_margin_utilization_pct,
        kelly_fraction: form.kelly_fraction,
      },
    })
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

async function control(action) {
  if (!props.run?.id) return
  if (action === 'flatten' && !window.confirm('Stop automation and close all automated positions at market?')) return
  error.value = ''
  busy.value = true
  try {
    await postJson(`/api/markets/runs/${encodeURIComponent(props.run.id)}/${action}`, {})
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

async function closePosition(posId) {
  if (!props.accountId) return
  busy.value = true
  error.value = ''
  try {
    await postJson(`/api/markets/accounts/${encodeURIComponent(props.accountId)}/positions/${encodeURIComponent(posId)}/close`, {})
    emit('changed')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="panel ma-auto-panel" data-testid="ma-automation-panel">
    <div class="auto-head">
      <div>
        <h2>Paper Automation</h2>
        <small class="muted">Server-side background loop · strict Tier-1 stops, staged winner trims &amp; risk caps</small>
      </div>
      <div v-if="run?.enabled" class="auto-status" :class="{ paused: !!run.paused_at }">
        {{ run.paused_at ? '❚❚ PAUSED' : '▶ RUNNING' }} · {{ run.strategy }}
      </div>
    </div>

    <p v-if="error" class="auto-err" role="alert">{{ error }}</p>

    <div v-if="run?.enabled" class="run-controls">
      <button v-if="!run.paused_at" type="button" :disabled="busy" @click="control('pause')">Pause entries</button>
      <button v-else type="button" class="primary-action" :disabled="busy" @click="control('resume')">Resume</button>
      <button type="button" :disabled="busy" @click="control('stop')">Stop automation</button>
      <button type="button" class="danger-btn" :disabled="busy" @click="control('flatten')">Stop &amp; flatten</button>
      <small class="muted">Risk: {{ run.risk_level }} · Interval: {{ run.interval }} · Last tick: {{ run.last_tick_at?.slice(11, 19) || 'pending' }} UTC</small>
    </div>

    <form v-else class="auto-form" @submit.prevent="start">
      <div class="auto-grid">
        <label>
          <span>Strategy</span>
          <select v-model="form.strategy">
            <option v-for="s in strategies" :key="s.id" :value="s.id">{{ s.label }}</option>
          </select>
        </label>
        <label>
          <span>Risk level</span>
          <select v-model="form.risk_level">
            <option value="conservative">Conservative</option>
            <option value="balanced">Balanced</option>
            <option value="aggressive">Aggressive</option>
          </select>
        </label>
        <label>
          <span>Interval</span>
          <select v-model="form.interval">
            <option value="5m">5m</option>
            <option value="15m">15m</option>
            <option value="1h">1h</option>
            <option value="1d">1d</option>
          </select>
        </label>
      </div>
      <p v-if="activeStrat" class="muted">{{ activeStrat.summary }}</p>

      <div v-if="availableSymbols.length" class="sym-pick">
        <span class="muted">Symbols ({{ form.symbols.length || 'auto-discover' }}):</span>
        <button v-for="sym in availableSymbols.slice(0, 14)" :key="sym" type="button"
                class="chip" :class="{ active: form.symbols.includes(sym) }" @click="toggleSym(sym)">{{ sym }}</button>
      </div>

      <details class="auto-adv">
        <summary>Advanced settings &amp; AI review</summary>
        <div class="adv-row">
          <label class="check"><input v-model="form.ai_review" type="checkbox"><span>Enable out-of-band Tier-2 OpenAI trade/odds review (within daily cap)</span></label>
          <label v-if="assetClass === 'futures'"><span>Max margin util (%)</span><input v-model.number="form.max_margin_utilization_pct" type="number" min="15" max="75"></label>
          <label v-if="assetClass === 'events'"><span>Kelly fraction</span><input v-model.number="form.kelly_fraction" type="number" min="0.05" max="0.5" step="0.05"></label>
        </div>
      </details>

      <button type="submit" class="primary-action" :disabled="busy || !accountId">
        {{ busy ? 'Starting…' : 'Start paper automation' }}
      </button>
    </form>

    <div class="pos-section">
      <h3>Open Positions ({{ positions.length }})</h3>
      <p v-if="!positions.length" class="muted">No open positions.</p>
      <table v-else class="mini-table">
        <thead><tr><th>Symbol</th><th>Side</th><th>Qty</th><th>Avg Entry</th><th>Mark</th><th>Stop / Target</th><th>Unrealized</th><th></th></tr></thead>
        <tbody>
          <tr v-for="p in positions" :key="p.id">
            <td><strong>{{ p.symbol }}</strong> <small v-if="p.source === 'automation'" class="auto-tag">AUTO</small></td>
            <td>{{ p.side.toUpperCase() }}</td>
            <td>{{ p.quantity }}</td>
            <td>{{ p.avg_entry }}</td>
            <td>{{ p.mark_price }}</td>
            <td>{{ p.stop_price || '—' }} / {{ p.target_price || '—' }}</td>
            <td :class="Number(p.unrealized_pnl) > 0 ? 'gain' : Number(p.unrealized_pnl) < 0 ? 'loss' : ''">{{ formatUsd(p.unrealized_pnl, true) }}</td>
            <td><button type="button" :disabled="busy" @click="closePosition(p.id)">Close</button></td>
          </tr>
        </tbody>
      </table>
    </div>

    <details v-if="closedPositions.length" class="closed-section">
      <summary>Closed / Settled Positions ({{ closedPositions.length }})</summary>
      <table class="mini-table">
        <thead><tr><th>Symbol</th><th>Side</th><th>Status</th><th>Reason</th><th>Realized P&amp;L</th></tr></thead>
        <tbody>
          <tr v-for="p in closedPositions.slice(0, 25)" :key="p.id">
            <td>{{ p.symbol }}</td><td>{{ p.side.toUpperCase() }}</td><td>{{ p.status }}</td>
            <td>{{ p.close_reason || '—' }}</td>
            <td :class="Number(p.realized_pnl) > 0 ? 'gain' : Number(p.realized_pnl) < 0 ? 'loss' : ''">{{ formatUsd(p.realized_pnl, true) }}</td>
          </tr>
        </tbody>
      </table>
    </details>

    <details v-if="run?.decisions?.length" class="closed-section">
      <summary>Latest Automation Decisions ({{ run.decisions.length }})</summary>
      <ul class="dec-list">
        <li v-for="d in run.decisions.slice(0, 20)" :key="d.id">
          <strong>{{ d.symbol }}</strong> · <code>{{ d.action }}</code> ({{ d.reason_code }}) — {{ d.reason_text }}
        </li>
      </ul>
    </details>
  </section>
</template>

<style scoped>
.ma-auto-panel { display: grid; gap: 12px; }
.auto-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; }
.auto-head h2 { margin: 0; font-size: 16px; }
.auto-status { padding: 4px 10px; border-radius: 99px; background: #dcfce7; color: #166534; font-size: 12px; font-weight: 700; }
.auto-status.paused { background: #fef3c7; color: #92400e; }
.auto-err { margin: 0; color: #dc2626; font-size: 12.5px; }
.run-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.auto-form { display: grid; gap: 10px; }
.auto-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 8px; }
.auto-grid label { display: grid; gap: 3px; font-size: 12px; font-weight: 600; }
.sym-pick { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.chip { padding: 2px 7px; font-size: 11.5px; border: 1px solid var(--term-border-strong, #cbd5e1); border-radius: 4px; background: transparent; cursor: pointer; }
.chip.active { background: var(--term-accent, #1d4ed8); color: #fff; border-color: var(--term-accent, #1d4ed8); }
.auto-adv { border: 1px solid var(--term-border, #e2e8f0); border-radius: 5px; padding: 6px 10px; font-size: 12.5px; }
.adv-row { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 8px; align-items: center; }
.check { display: inline-flex; align-items: center; gap: 6px; }
.pos-section h3 { margin: 0 0 6px; font-size: 14px; }
.mini-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.mini-table th, .mini-table td { padding: 5px 7px; border-bottom: 1px solid var(--term-border, #e2e8f0); text-align: left; }
.auto-tag { padding: 1px 4px; border-radius: 3px; background: #dbeafe; color: #1e40af; font-size: 10px; font-weight: 700; }
.closed-section { font-size: 12.5px; }
.dec-list { margin: 6px 0 0; padding-left: 16px; display: grid; gap: 4px; font-size: 12px; }
.muted { color: var(--term-text-muted, #64748b); font-size: 12px; margin: 0; }
.gain { color: #15803d; font-weight: 600; }
.loss { color: #dc2626; font-weight: 600; }
.danger-btn { border: 1px solid #dc2626; color: #dc2626; background: transparent; padding: 5px 10px; border-radius: 5px; cursor: pointer; }
</style>
