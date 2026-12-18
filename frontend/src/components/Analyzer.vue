<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import HorizonPicker from './HorizonPicker.vue'
import AnalyzerResult from './AnalyzerResult.vue'
import SymbolSuggestInput from './SymbolSuggestInput.vue'
import { DEFAULT_SYMBOL } from '../routes'
import { ANALYZER_HORIZON_LIST, DEFAULT_HORIZON, formatTimestamp } from '../horizons'
import PortfolioSwitcher from './PortfolioSwitcher.vue'
import {
  FALLBACK_REASONS,
  holdDaysMax,
  HOLD_DAYS_MIN,
  MAX_REASONING_LENGTH,
  MAX_REASONS,
  MAX_TARGETS,
  MIN_TARGETS,
  buildAnalyzeRequest,
  createEmptyTarget,
  expiryDateBounds,
  fetchAnalyzeReasons,
  formatDuration,
  formatQuoteAge,
  runAnalyze,
} from '../analyzer'

const props = defineProps({
  portfolio: { type: Object, default: null },
  portfolios: { type: Array, default: () => [] },
  // Account onboarding default (scalp, intraday, swing or long_term). Applied once, before the user picks.
  preferredHorizon: { type: String, default: null },
})
const emit = defineEmits(['select'])

const targets = ref([{ ...createEmptyTarget('stock'), symbol: DEFAULT_SYMBOL }])
const horizon = ref(props.preferredHorizon || DEFAULT_HORIZON)
let horizonTouched = false
watch(() => props.preferredHorizon, value => {
  if (value && !horizonTouched && !running.value && !response.value) horizon.value = value
})
watch(horizon, value => { if (value !== (props.preferredHorizon || DEFAULT_HORIZON)) horizonTouched = true })
const holdDays = ref('')
const selectedReasons = ref([])
const reasoning = ref('')
const side = ref('long')

const reasonsCatalog = ref(FALLBACK_REASONS.map(item => ({ ...item })))
const reasonsFallbackNote = ref('')

const validationErrors = ref({})
const targetErrors = ref([])
const submittedOnce = ref(false)

const running = ref(false)
const statusMessage = ref('')
const errorMessage = ref('')
const unavailableMessage = ref('')
const response = ref(null)
const analyzedHorizon = ref(DEFAULT_HORIZON)

let reasonsController = null
let analyzeController = null

const hasStockTarget = computed(() => targets.value.some(t => t.kind === 'stock'))
const hasOptionTarget = computed(() => targets.value.some(t => t.kind === 'option'))
const canAddTarget = computed(() => targets.value.length < MAX_TARGETS)
const reasoningLength = computed(() => reasoning.value.length)
const durationPreview = computed(() => formatDuration(horizon.value, holdDays.value === '' ? null : Number(holdDays.value)))
const expiryBounds = computed(() => expiryDateBounds())

function addTarget(kind = 'stock') {
  if (targets.value.length >= MAX_TARGETS || running.value) return
  targets.value.push(createEmptyTarget(kind))
  if (submittedOnce.value) revalidate()
}

function removeTarget(index) {
  if (targets.value.length <= MIN_TARGETS || running.value) return
  targets.value.splice(index, 1)
  if (submittedOnce.value) revalidate()
}

function setTargetKind(index, nextKind) {
  const current = targets.value[index]
  if (!current || current.kind === nextKind) return
  if (nextKind === 'option') {
    targets.value[index] = {
      id: current.id,
      kind: 'option',
      underlying: current.symbol || '',
      expiry: '',
      strike: '',
      right: 'call',
    }
  } else {
    targets.value[index] = {
      id: current.id,
      kind: 'stock',
      symbol: current.underlying || '',
    }
  }
  if (submittedOnce.value) revalidate()
}

function toggleReason(id) {
  if (running.value) return
  const idx = selectedReasons.value.indexOf(id)
  if (idx >= 0) {
    selectedReasons.value.splice(idx, 1)
  } else if (selectedReasons.value.length < MAX_REASONS) {
    selectedReasons.value.push(id)
  }
  if (submittedOnce.value) revalidate()
}

function buildCurrentInput() {
  return {
    targets: targets.value,
    horizon: horizon.value,
    hold_days: holdDays.value === '' || holdDays.value === null ? null : Number(holdDays.value),
    reasons: selectedReasons.value,
    reasoning: reasoning.value,
    side: hasOptionTarget.value ? 'long' : side.value,
    portfolio_id: props.portfolio?.id || undefined,
  }
}

function revalidate() {
  const checked = buildAnalyzeRequest(buildCurrentInput())
  validationErrors.value = checked.errors
  targetErrors.value = checked.targetErrors
  return checked
}

async function submitAnalysis() {
  if (running.value) return
  submittedOnce.value = true
  errorMessage.value = ''
  unavailableMessage.value = ''
  statusMessage.value = ''

  const checked = revalidate()
  if (!checked.ok) {
    return
  }

  analyzeController?.abort()
  const controller = new AbortController()
  analyzeController = controller
  running.value = true
  statusMessage.value = `Analyzing ${checked.payload.targets.length} ${checked.payload.targets.length === 1 ? 'target' : 'targets'}…`

  const requestedHorizon = checked.payload.horizon
  try {
    const outcome = await runAnalyze(checked.payload, globalThis.fetch, { signal: controller.signal })
    if (analyzeController !== controller) return
    if (outcome.aborted) {
      statusMessage.value = 'Analysis cancelled. No orders were placed.'
      return
    }
    if (!outcome.ok) {
      response.value = null
      if (outcome.unavailable) {
        unavailableMessage.value = outcome.error
      } else {
        errorMessage.value = outcome.error
      }
      statusMessage.value = ''
      return
    }
    analyzedHorizon.value = requestedHorizon
    response.value = outcome.data
    statusMessage.value = ''
  } finally {
    if (analyzeController === controller) {
      analyzeController = null
      running.value = false
    }
  }
}

function cancelAnalysis() {
  if (!running.value || !analyzeController) return
  analyzeController.abort()
}

function resetForm() {
  if (running.value) cancelAnalysis()
  targets.value = [{ ...createEmptyTarget('stock'), symbol: DEFAULT_SYMBOL }]
  horizon.value = props.preferredHorizon || DEFAULT_HORIZON
  horizonTouched = false
  holdDays.value = ''
  selectedReasons.value = []
  reasoning.value = ''
  side.value = 'long'
  validationErrors.value = {}
  targetErrors.value = []
  submittedOnce.value = false
  errorMessage.value = ''
  unavailableMessage.value = ''
  statusMessage.value = ''
  response.value = null
}

onMounted(async () => {
  reasonsController = new AbortController()
  try {
    const loaded = await fetchAnalyzeReasons(globalThis.fetch, { signal: reasonsController.signal })
    if (!reasonsController.signal.aborted) {
      reasonsCatalog.value = loaded.reasons
      reasonsFallbackNote.value = loaded.fallbackUsed ? loaded.error : ''
    }
  } catch (cause) {
    if (cause?.name !== 'AbortError') {
      reasonsCatalog.value = FALLBACK_REASONS.map(item => ({ ...item }))
    }
  }
})

onBeforeUnmount(() => {
  reasonsController?.abort()
  analyzeController?.abort()
})
</script>

<template>
  <div class="page-heading">
    <div>
      <p class="eyebrow">DECISION SUPPORT · PAPER TRADING ONLY</p>
      <h1>Trade Analyzer</h1>
      <p class="intro">
        Evaluate up to {{ MAX_TARGETS }} stock or option ideas against Bullward's liquidity, freshness, and risk gates.
        Decision support only, paper trading only — no orders are ever placed from this page.
      </p>
    </div>
    <PortfolioSwitcher v-if="portfolios.length && portfolio" class="book-picker portfolio-picker" label="Sizing paper portfolio"
                       :portfolios="portfolios" :model-value="portfolio.id" :disabled="running" @change="emit('select', $event)" />
  </div>

  <section class="panel tool-panel analyzer-form-panel" aria-labelledby="analyzer-form-heading">
    <h2 id="analyzer-form-heading">Configure trade idea</h2>
    <form class="analyzer-form" novalidate @submit.prevent="submitAnalysis">
      <fieldset class="analyzer-fieldset" :disabled="running">
        <legend>Targets ({{ targets.length }} / {{ MAX_TARGETS }})</legend>
        <div class="analyzer-targets-list">
          <div
            v-for="(row, index) in targets"
            :key="row.id"
            class="analyzer-target-row"
            :data-testid="`analyzer-target-row-${index}`"
          >
            <div class="target-row-head">
              <span class="target-index">Target {{ index + 1 }}</span>
              <div class="target-kind-toggle" role="group" :aria-label="`Target ${index + 1} instrument type`">
                <button
                  type="button"
                  class="quiet"
                  :aria-pressed="row.kind === 'stock'"
                  @click="setTargetKind(index, 'stock')"
                >Stock / ETF</button>
                <button
                  type="button"
                  class="quiet"
                  :aria-pressed="row.kind === 'option'"
                  @click="setTargetKind(index, 'option')"
                >Option</button>
              </div>
              <button
                type="button"
                class="quiet remove-target-btn"
                :disabled="targets.length <= MIN_TARGETS"
                :aria-label="`Remove target ${index + 1}`"
                @click="removeTarget(index)"
              >Remove</button>
            </div>

            <div v-if="row.kind === 'stock'" class="target-fields stock-fields">
              <label :class="{ invalid: Boolean(targetErrors[index]?.symbol) }">
                <span>Stock / ETF symbol</span>
                <SymbolSuggestInput
                  v-model="row.symbol"
                  maxlength="16"
                  placeholder="Company or ticker, e.g. AAPL"
                  :invalid="Boolean(targetErrors[index]?.symbol)"
                  @input="submittedOnce && revalidate()"
                  @pick="submittedOnce && revalidate()"
                />
                <small v-if="targetErrors[index]?.symbol" class="field-error">{{ targetErrors[index].symbol }}</small>
              </label>
            </div>

            <div v-else class="target-fields option-fields">
              <label :class="{ invalid: Boolean(targetErrors[index]?.underlying) }">
                <span>Underlying</span>
                <input
                  v-model="row.underlying"
                  type="text"
                  maxlength="16"
                  autocomplete="off"
                  placeholder="e.g. AAPL"
                  :aria-invalid="Boolean(targetErrors[index]?.underlying)"
                  @input="submittedOnce && revalidate()"
                />
                <small v-if="targetErrors[index]?.underlying" class="field-error">{{ targetErrors[index].underlying }}</small>
              </label>
              <label :class="{ invalid: Boolean(targetErrors[index]?.expiry) }">
                <span>Expiry</span>
                <input
                  v-model="row.expiry"
                  type="date"
                  :min="expiryBounds.min"
                  :max="expiryBounds.max"
                  :aria-invalid="Boolean(targetErrors[index]?.expiry)"
                  @change="submittedOnce && revalidate()"
                />
                <small v-if="targetErrors[index]?.expiry" class="field-error">{{ targetErrors[index].expiry }}</small>
              </label>
              <label :class="{ invalid: Boolean(targetErrors[index]?.strike) }">
                <span>Strike ($)</span>
                <input
                  v-model="row.strike"
                  type="number"
                  step="0.5"
                  min="0.01"
                  placeholder="250.00"
                  :aria-invalid="Boolean(targetErrors[index]?.strike)"
                  @input="submittedOnce && revalidate()"
                />
                <small v-if="targetErrors[index]?.strike" class="field-error">{{ targetErrors[index].strike }}</small>
              </label>
              <label :class="{ invalid: Boolean(targetErrors[index]?.right) }">
                <span>Contract right</span>
                <select v-model="row.right" @change="submittedOnce && revalidate()">
                  <option value="call">Long Call</option>
                  <option value="put">Long Put</option>
                </select>
                <small v-if="targetErrors[index]?.right" class="field-error">{{ targetErrors[index].right }}</small>
              </label>
            </div>
          </div>
        </div>

        <div class="analyzer-target-actions">
          <button type="button" :disabled="!canAddTarget" @click="addTarget('stock')">+ Add stock</button>
          <button type="button" :disabled="!canAddTarget" @click="addTarget('option')">+ Add option</button>
          <small class="muted">Compare up to {{ MAX_TARGETS }} targets in one analysis pass.</small>
        </div>
        <p v-if="validationErrors.targets" class="field-error" role="alert">{{ validationErrors.targets }}</p>
      </fieldset>

      <div class="analyzer-duration-block">
        <HorizonPicker v-model="horizon" :options="ANALYZER_HORIZON_LIST" :disabled="running" label="Duration & trading horizon" />
        <div class="analyzer-duration-row">
          <label class="hold-days-field" :class="{ invalid: Boolean(validationErrors.hold_days) }">
            <span>Planned hold days <small>(optional, {{ HOLD_DAYS_MIN }}–{{ holdDaysMax(horizon).toLocaleString('en-US') }})</small></span>
            <input
              v-model="holdDays"
              type="number"
              :min="HOLD_DAYS_MIN"
              :max="holdDaysMax(horizon)"
              step="1"
              placeholder="Optional"
              :disabled="running"
              :aria-invalid="Boolean(validationErrors.hold_days)"
              @input="submittedOnce && revalidate()"
            />
            <small v-if="validationErrors.hold_days" class="field-error">{{ validationErrors.hold_days }}</small>
          </label>
          <div class="duration-preview">
            <span class="label">Selected window</span>
            <strong>{{ durationPreview }}</strong>
          </div>
        </div>
      </div>

      <fieldset class="analyzer-fieldset" :disabled="running">
        <legend>Direction</legend>
        <div v-if="hasStockTarget && !hasOptionTarget" class="side-toggle" role="group" aria-label="Stock trade direction">
          <button
            type="button"
            class="side-chip"
            :aria-pressed="side === 'long'"
            @click="side = 'long'"
          >▲ Long</button>
          <button
            type="button"
            class="side-chip"
            :aria-pressed="side === 'short'"
            @click="side = 'short'"
          >▼ Short</button>
        </div>
        <p v-else class="muted">
          Direction is Long — options are evaluated as long call or long put only.
        </p>
        <p v-if="validationErrors.side" class="field-error" role="alert">{{ validationErrors.side }}</p>
      </fieldset>

      <fieldset class="analyzer-fieldset" :disabled="running">
        <legend>Trade reasons ({{ selectedReasons.length }} / {{ MAX_REASONS }} optional)</legend>
        <div class="reason-chips" role="group" aria-label="Trade reasons">
          <button
            v-for="reason in reasonsCatalog"
            :key="reason.id"
            type="button"
            class="reason-chip"
            :aria-pressed="selectedReasons.includes(reason.id)"
            :disabled="!selectedReasons.includes(reason.id) && selectedReasons.length >= MAX_REASONS"
            :title="reason.description"
            @click="toggleReason(reason.id)"
          >
            <span v-if="selectedReasons.includes(reason.id)" aria-hidden="true">✓ </span>{{ reason.label }}
          </button>
        </div>
        <small v-if="reasonsFallbackNote" class="muted">{{ reasonsFallbackNote }}</small>
        <p v-if="validationErrors.reasons" class="field-error" role="alert">{{ validationErrors.reasons }}</p>
      </fieldset>

      <div class="analyzer-reasoning-block">
        <div class="reasoning-label-row">
          <label for="analyzer-reasoning">Thesis &amp; reasoning <small>(optional)</small></label>
          <span class="reasoning-counter numeric" :class="{ 'near-limit': reasoningLength > MAX_REASONING_LENGTH - 150 }">
            {{ reasoningLength.toLocaleString() }} / {{ MAX_REASONING_LENGTH.toLocaleString() }}
          </span>
        </div>
        <textarea
          id="analyzer-reasoning"
          v-model="reasoning"
          rows="4"
          :maxlength="MAX_REASONING_LENGTH"
          :disabled="running"
          :aria-invalid="Boolean(validationErrors.reasoning)"
          placeholder="Describe your catalyst, invalidation level, or why you expect this move…"
          @input="submittedOnce && revalidate()"
        ></textarea>
        <small v-if="validationErrors.reasoning" class="field-error" role="alert">{{ validationErrors.reasoning }}</small>
      </div>

      <div class="analyzer-submit-row">
        <button type="submit" class="primary-action" :disabled="running" data-testid="analyzer-submit">
          {{ running ? 'Analyzing…' : 'Analyze' }}
        </button>
        <button v-if="running" type="button" @click="cancelAnalysis" data-testid="analyzer-cancel">
          Cancel
        </button>
        <button type="button" class="quiet" :disabled="running" @click="resetForm">
          Reset
        </button>
        <small class="muted">
          Decision support only · Paper trading only · No orders are ever placed here.
        </small>
      </div>
      <p v-if="validationErrors.portfolio_id" class="field-error" role="alert">{{ validationErrors.portfolio_id }}</p>
    </form>
  </section>

  <section
    class="analyzer-results-region"
    aria-live="polite"
    :aria-busy="running"
    aria-label="Analysis results"
    data-testid="analyzer-results-region"
  >
    <div v-if="statusMessage" class="panel notice analyzer-status-box" role="status">
      <p>{{ statusMessage }}</p>
    </div>

    <div v-if="unavailableMessage" class="panel notice analyzer-unavailable" role="status" data-testid="analyzer-unavailable">
      <h2>Analyzer temporarily unavailable</h2>
      <p>{{ unavailableMessage }}</p>
      <p class="muted">Decision support only · Paper trading only · Your paper portfolios are untouched.</p>
    </div>

    <div v-if="errorMessage" class="panel notice error analyzer-error" role="alert" data-testid="analyzer-error">
      <h2>Could not complete analysis</h2>
      <p>{{ errorMessage }}</p>
    </div>

    <template v-if="response">
      <div
        v-for="banner in response.banners"
        :key="banner.id"
        class="analyzer-data-banner"
        :class="`banner-${banner.severity}`"
        :role="banner.severity === 'bad' ? 'alert' : 'status'"
        data-testid="analyzer-data-banner"
      >
        <span class="banner-icon" aria-hidden="true">{{ banner.icon }}</span>
        <div>
          <strong>{{ banner.title }}</strong>
          <p>{{ banner.detail }}</p>
        </div>
      </div>

      <div class="analyzer-response-meta">
        <span><strong>Source:</strong> {{ response.dataStatus.sourceLabel }}</span>
        <span v-if="response.dataStatus.quoteAgeMs !== null">
          <strong>Quote age:</strong> {{ formatQuoteAge(response.dataStatus.quoteAgeMs) }}
        </span>
        <span v-if="response.dataStatus.schwabState">
          <strong>Schwab:</strong> {{ response.dataStatus.schwabState }}
        </span>
        <span v-if="response.generatedAt">
          <strong>Generated:</strong> {{ formatTimestamp(response.generatedAt) }}
        </span>
      </div>

      <ul v-if="response.notes.length" class="analyzer-response-notes" aria-label="Analysis notes">
        <li v-for="(note, idx) in response.notes" :key="idx">{{ note }}</li>
      </ul>

      <AnalyzerResult
        v-for="(item, idx) in response.results"
        :key="item.targetLabel + '-' + idx"
        :result="item"
        :horizon="analyzedHorizon"
      />

      <p v-if="!response.results.length" class="panel notice" role="status">
        The analyzer returned no target results.
      </p>
    </template>
  </section>
</template>

<style scoped>
.analyzer-form-panel h2 {
  margin-bottom: 14px;
}
.analyzer-form {
  display: grid;
  gap: 18px;
}
.analyzer-fieldset {
  border: 0;
  padding: 0;
  margin: 0;
  display: grid;
  gap: 10px;
}
.analyzer-fieldset legend {
  font-size: 11px;
  letter-spacing: 1.4px;
  text-transform: uppercase;
  font-weight: 700;
  color: #748279;
  margin-bottom: 8px;
}

.analyzer-targets-list {
  display: grid;
  gap: 12px;
}
.analyzer-target-row {
  padding: 12px 14px;
  border: 1px solid #d5e2d7;
  border-radius: 8px;
  background: #f8faf7;
  display: grid;
  gap: 10px;
}
.target-row-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.target-index {
  font-size: 12px;
  font-weight: 700;
  color: #465b50;
}
.target-kind-toggle {
  display: inline-flex;
  gap: 6px;
}
.target-kind-toggle button[aria-pressed="true"] {
  background: #e7f3eb;
  border-color: #245640;
  color: #1c4433;
}
.remove-target-btn {
  margin-left: auto;
}

.target-fields {
  display: grid;
  gap: 10px 14px;
}
.stock-fields {
  grid-template-columns: minmax(180px, 260px);
}
.option-fields {
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
}
.target-fields label,
.hold-days-field {
  display: grid;
  gap: 5px;
  font-size: 13px;
}
.target-fields input,
.target-fields select,
.hold-days-field input {
  width: 100%;
  min-height: 39px;
  font: inherit;
  padding: 7px 10px;
  border: 1px solid #d3ded5;
  border-radius: 6px;
  background: #ffffff;
  color: #284c3f;
}
label.invalid input,
label.invalid select {
  border-color: #b91c1c;
}
.field-error {
  color: #b91c1c;
  font-size: 12px;
  margin: 0;
}

.analyzer-target-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.analyzer-duration-block {
  display: grid;
  gap: 10px;
}
.analyzer-duration-row {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 14px 22px;
}
.hold-days-field {
  max-width: 240px;
}
.duration-preview {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding-bottom: 6px;
}

.side-toggle {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
}
.side-chip {
  padding: 8px 14px;
}
.side-chip[aria-pressed="true"] {
  background: #e7f3eb;
  border-color: #245640;
  color: #1c4433;
  box-shadow: inset 0 0 0 1px #245640;
}

.reason-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.reason-chip {
  padding: 7px 12px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 500;
  background: #f8faf7;
}
.reason-chip[aria-pressed="true"] {
  background: #245640;
  border-color: #245640;
  color: #ffffff;
  font-weight: 600;
}
.reason-chip:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.analyzer-reasoning-block {
  display: grid;
  gap: 6px;
}
.reasoning-label-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 10px;
  font-size: 13px;
}
.reasoning-counter {
  font-size: 12px;
  color: #6a7b70;
}
.reasoning-counter.near-limit {
  color: #b45309;
  font-weight: 600;
}
.analyzer-reasoning-block textarea {
  width: 100%;
  font: inherit;
  padding: 10px 12px;
  border: 1px solid #d3ded5;
  border-radius: 6px;
  background: #f8faf7;
  color: #233b33;
  resize: vertical;
  min-height: 92px;
}

.analyzer-submit-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding-top: 4px;
}

.analyzer-results-region {
  display: grid;
  gap: 14px;
}
.analyzer-status-box,
.analyzer-unavailable,
.analyzer-error {
  padding: 20px 22px;
}
.analyzer-unavailable h2,
.analyzer-error h2 {
  margin: 0 0 8px;
}
.analyzer-unavailable p,
.analyzer-error p,
.analyzer-status-box p {
  margin: 4px 0;
}

.analyzer-data-banner {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 16px;
  border-radius: 8px;
  border: 1px solid #dfe6df;
  border-left-width: 5px;
  font-size: 13px;
}
.analyzer-data-banner p {
  margin: 3px 0 0;
  line-height: 1.45;
}
.banner-icon {
  font-size: 16px;
  line-height: 1.2;
  flex: none;
}
.analyzer-data-banner.banner-warn {
  background: #fffbeb;
  border-color: #f1d08a;
  border-left-color: #b45309;
  color: #78350f;
}
.analyzer-data-banner.banner-bad {
  background: #fef2f2;
  border-color: #f3b0b0;
  border-left-color: #b91c1c;
  color: #7f1d1d;
}
.analyzer-data-banner.banner-info {
  background: #f4f7f5;
  border-color: #cfdcd3;
  border-left-color: #4b6559;
  color: #2c4338;
}

.analyzer-response-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  font-size: 12px;
  color: #536a5e;
  padding: 4px 2px;
}
.analyzer-response-notes {
  margin: 0;
  padding: 10px 16px 10px 30px;
  border: 1px solid #dfe6df;
  border-radius: 8px;
  background: #fafbf9;
  font-size: 13px;
  color: #465b50;
  display: grid;
  gap: 4px;
}
</style>
