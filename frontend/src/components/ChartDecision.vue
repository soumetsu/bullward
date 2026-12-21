<script setup>
import { computed, shallowRef, ref, nextTick, onBeforeUnmount, onMounted } from 'vue'
import { postJson, requestJson } from '../api'
import {
  assessmentCard, assessmentSummaryText, compareAssessments, recentAssessments, rememberAssessment, stepRows, utcMinute,
  percent,
} from '../assessmentView'
import { voiceLink } from '../voiceConnection'
import FrozenChartCapture from './FrozenChartCapture.vue'
import ChartAssessment from './ChartAssessment.vue'

const emit = defineEmits(['busy', 'ask-again', 'discuss', 'key-status'])
const props = defineProps({ historyScope: { type: String, required: true }, blockedReason: String })
const snapshot = shallowRef(null)
const decision = shallowRef(null)
const capture = ref('')
const exporter = ref(null)
const error = ref('')
const busy = ref(false)
const heading = ref(null)
const now = ref(Date.now())
const marks = ref({})
const previous = ref(null)
const recent = ref([])
const earlier = ref(false)
const copied = ref(false)
let retryTimer
let stepTimer
let copyTimer
let pending
let historyRequest
let freshnessTimer
const fromChat = ref(false)
const providerIssue = computed(() => decision.value?.analyst.provider_issue ?? decision.value?.reviewer.provider_issue)
const retrySeconds = computed(() => providerIssue.value?.retry_at
  ? Math.max(0, Math.ceil((Date.parse(providerIssue.value.retry_at) - now.value) / 1000))
  : 0)
const failureTitle = computed(() => ({
  quota: 'OpenAI API limits reached',
  rate_limit: 'OpenAI is temporarily rate-limiting analysis',
  unknown_429: 'OpenAI declined the request with HTTP 429',
})[providerIssue.value?.kind])
const utc = (value) => value.replace('T', ' ').replace(/(?:\.0+)?(?:Z|\+00:00)$/, ' UTC')
const card = computed(() => assessmentCard(decision.value, now.value))
const steps = computed(() => stepRows(marks.value, now.value))
const comparison = computed(() => decision.value && !earlier.value && previous.value
  ? compareAssessments(previous.value, decision.value) : '')
const history = computed(() => recent.value.filter(item => item.id !== decision.value?.id).slice(0, 5))

onMounted(async () => {
  freshnessTimer = setInterval(() => { now.value = Date.now() }, 30_000)
  try {
    const settings = await requestJson('/api/ai/providers')
    emit('key-status', { openai: Boolean(settings.providers?.openai?.configured) })
  } catch { /* unknown: leave the button enabled; the analysis reports a missing key itself */ }
})

function updateRetryClock() {
  clearInterval(retryTimer)
  now.value = Date.now()
  if (retrySeconds.value && !fromChat.value) {
    retryTimer = setInterval(() => {
      now.value = Date.now()
      if (!retrySeconds.value) clearInterval(retryTimer)
    }, 250)
  }
}

function mark(step) {
  marks.value = { ...marks.value, [step]: Date.now() }
  now.value = Date.now()
}

function remember(result) {
  earlier.value = false
  const stored = rememberAssessment(localStorage, result, Date.now(), props.historyScope)
  previous.value = stored.previous
  recent.value = stored.recent
}

async function run(selection) {
  if (busy.value || (!fromChat.value && retrySeconds.value)) {
    heading.value?.focus()
    return
  }
  busy.value = true
  historyRequest?.abort()
  const controller = new AbortController()
  pending = controller
  fromChat.value = false
  earlier.value = false
  emit('busy', true)
  clearInterval(retryTimer)
  error.value = ''
  decision.value = null
  marks.value = selection ? {} : { reused: true }
  clearInterval(stepTimer)
  stepTimer = setInterval(() => { now.value = Date.now() }, 200)
  if (selection) {
    snapshot.value = null
    capture.value = ''
  }
  await nextTick()
  heading.value?.focus()
  try {
    if (selection) {
      mark('snapshot')
      const frozen = await postJson('/api/decision-snapshots', selection, controller.signal)
      mark('capture')
      capture.value = await exporter.value.take(frozen)
      if (controller.signal.aborted) return
      snapshot.value = frozen
    }
    mark('decision')
    decision.value = await postJson('/api/decisions', { snapshot_id: snapshot.value.id, image_url: capture.value }, controller.signal)
    if (controller.signal.aborted) return
    mark(decision.value.status === 'provider_error' ? 'failed' : 'done')
    remember(decision.value)
    updateRetryClock()
  } catch (cause) {
    if (controller.signal.aborted) return
    mark('failed')
    error.value = cause.message
  } finally {
    pending = null
    clearInterval(stepTimer)
    busy.value = false
    if (!controller.signal.aborted) emit('busy', false)
  }
}

function showChatAssessment(frozen, result) {
  if (busy.value) return false
  historyRequest?.abort()
  snapshot.value = frozen.snapshot
  capture.value = frozen.attachment.image_url
  decision.value = result
  error.value = ''
  fromChat.value = true
  marks.value = {}
  remember(result)
  updateRetryClock()
  return true
}

function clearChatAssessment() {
  if (!fromChat.value) return
  clearInterval(retryTimer)
  fromChat.value = false
  snapshot.value = null
  capture.value = ''
  decision.value = null
}

async function openEarlier(item, showEarlier = true) {
  if (busy.value) return
  historyRequest?.abort()
  const controller = new AbortController()
  historyRequest = controller
  try {
    const result = await requestJson(`/api/decisions/${encodeURIComponent(item.id)}`, { signal: controller.signal })
    if (controller.signal.aborted) return
    decision.value = result
    snapshot.value = { facts: result.facts ?? {} }
    capture.value = result.capture?.url ?? ''
    marks.value = {}
    error.value = ''
    fromChat.value = false
    earlier.value = showEarlier
    now.value = Date.now()
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause.message
  } finally {
    if (historyRequest === controller) historyRequest = null
  }
}

function showLatest() {
  const latest = recent.value[0]
  if (latest) openEarlier(latest, false)
}

async function copySummary() {
  try {
    await navigator.clipboard.writeText(assessmentSummaryText(decision.value))
    copied.value = true
    clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copied.value = false }, 1500)
  } catch {
    error.value = 'Copy failed: the browser blocked clipboard access.'
  }
}

function discuss() {
  emit('discuss', decision.value, assessmentSummaryText(decision.value))
}

onBeforeUnmount(() => {
  pending?.abort()
  historyRequest?.abort()
  if (busy.value) emit('busy', false)
  clearInterval(retryTimer)
  clearInterval(stepTimer)
  clearInterval(freshnessTimer)
  clearTimeout(copyTimer)
})
defineExpose({ ask: run, showChatAssessment, clearChatAssessment })
</script>

<template>
  <FrozenChartCapture ref="exporter" />
  <section v-if="busy || error || snapshot" id="chart-decision" class="panel tool-panel chart-decision chart-decision-active" aria-labelledby="decision-title">
    <h2 id="decision-title" ref="heading" tabindex="-1"><span class="ai-star" role="img" aria-label="AI-powered" title="AI-powered"></span> Chart analysis</h2>
    <ol v-if="marks.decision != null || marks.snapshot != null" class="ask-steps" aria-label="Analysis progress">
      <li v-for="row in steps" :key="row.key" :data-state="row.state">
        <span class="step-mark" aria-hidden="true"></span>{{ row.label }}
        <span class="step-time">{{ row.state === 'reused' ? 'reused' : row.state === 'pending' ? '' : row.time }}</span>
      </li>
    </ol>
    <p v-if="busy" role="status">{{ capture ? 'Waiting for analysis and review…' : 'Freezing chart at the selected candle…' }}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="decision">
      <p v-if="earlier" class="earlier-note">Viewing an earlier assessment. <button type="button" class="mini" @click="showLatest">Show latest</button></p>
      <div class="assessment-card" data-testid="assessment-card" :data-proposal="card.proposal ?? 'none'">
        <ChartAssessment :decision="decision" />
        <dl class="card-grid">
          <div><dt>Choice</dt><dd class="card-proposal">{{ card.proposal ?? '—' }}</dd></div>
          <div><dt>Probability</dt><dd>{{ card.probability || '—' }}</dd></div>
          <div><dt>Reviewer</dt><dd>{{ card.verdict ?? card.reviewerStatus ?? '—' }}</dd></div>
          <div><dt>Check</dt><dd :data-valid="card.valid">{{ card.status }}</dd></div>
          <div v-if="card.strategy"><dt>Strategy</dt><dd>{{ card.strategy }}<template v-if="card.regime"> · {{ card.regime }}</template></dd></div>
          <div><dt>Freshness</dt><dd :data-state="card.freshness.state">{{ card.freshness.text }}</dd></div>
        </dl>
        <p v-if="card.evidence" class="card-evidence"><strong>Evidence</strong> · {{ card.evidence }}</p>
        <p v-if="comparison" class="card-compare" data-testid="assessment-compare">
          <strong>vs previous</strong> ({{ utcMinute(previous.decision_time) }} · {{ previous.proposal ?? 'no choice' }}<template v-if="previous.probability != null"> · {{ percent(previous.probability) }}</template>) · {{ comparison }}
        </p>
        <div class="card-actions">
          <button type="button" :disabled="!!blockedReason || (!fromChat && retrySeconds > 0)"
                  :title="blockedReason || (retrySeconds ? `Retry available in ${retrySeconds}s` : 'Assess the current chart again (Alt+A)')"
                  @click="emit('ask-again')">Ask again</button>
          <button type="button" :disabled="busy" title="Add this assessment to the Chat agent as context" @click="discuss">Discuss in chat</button>
          <button type="button" @click="copySummary">{{ copied ? 'Copied' : 'Copy summary' }}</button>
        </div>
      </div>
    </template>
    <figure v-if="capture">
      <img :src="capture" alt="Frozen chart supplied to the Decisions API">
      <figcaption>{{ snapshot.facts.symbol }} · {{ snapshot.facts.interval }} · cutoff {{ snapshot.facts.decision_time ? utc(snapshot.facts.decision_time) : '—' }}</figcaption>
    </figure>
    <template v-if="decision">
      <div v-if="providerIssue" role="alert">
        <p><strong>{{ failureTitle }}</strong></p>
        <p v-if="providerIssue.kind === 'quota'">Review <a href="https://platform.openai.com/usage" target="_blank" rel="noopener noreferrer">API usage</a> and <a href="https://platform.openai.com/settings/organization/billing/overview" target="_blank" rel="noopener noreferrer">billing</a> for the project attached to your key before retrying.</p>
        <button v-if="!fromChat && !earlier && snapshot?.id" :disabled="busy || retrySeconds > 0" @click="run()">
          {{ retrySeconds ? `Retry available in ${retrySeconds}s` : 'Retry analysis of this chart' }}
        </button>
      </div>
      <p v-else><strong>Final check</strong> · {{ decision.status }} · {{ decision.eligible_for_paper_order ? 'Eligible for paper review workflow' : 'Ineligible for a paper order' }}</p>
      <p>{{ decision.explanation }}</p>
      <p v-if="decision.visual_comparison">
        <strong>Crossover comparison</strong> · Analyst: {{ decision.visual_comparison.model }} ·
        Python: {{ decision.visual_comparison.calculated }} · {{ decision.visual_comparison.status }}
      </p>
      <details class="role-details">
        <summary>Analyst and reviewer detail</summary>
        <div class="decision-roles">
          <section v-for="(role, label) in { Analyst: decision.analyst, Reviewer: decision.reviewer }" :key="label">
            <h3>{{ label }}</h3>
            <p class="muted">{{ role.provider }} · {{ role.model }} · {{ role.status }}</p>
            <p v-if="role.called_at">Decision API call · <time :datetime="role.called_at">{{ new Date(role.called_at).toISOString().slice(0, 19).replace('T', ' ') }} UTC</time></p>
            <dl v-for="question in role.questions" :key="question.name">
              <dt>{{ question.name }} · {{ question.instructions }}</dt>
              <dd>{{ role.answers[question.name] ?? 'No answer' }}</dd>
            </dl>
            <details>
              <summary>Allowed answers</summary>
              <p v-for="question in role.questions" :key="question.name">
                {{ question.name }} · {{ question.choices.map((choice) => choice.value).join(', ') }}
              </p>
            </details>
          </section>
        </div>
      </details>
      <p class="muted">Decision {{ decision.id }} · {{ decision.facts?.market_data }} market data</p>
      <div class="automation-controls">
        <a v-if="decision.capture" :href="decision.capture.url">Open saved PNG</a>
        <a :href="voiceLink(decision.id)">Voice review</a>
      </div>
    </template>
    <section v-if="history.length && !busy" class="recent-assessments" :aria-label="`Recent ${history[0].symbol} assessments`">
      <h3>Recent {{ history[0].symbol }} assessments <small>this browser</small></h3>
      <div class="table-scroll" tabindex="0" aria-label="Recent assessment records">
        <table>
          <thead><tr><th scope="col">Cutoff</th><th scope="col">Int.</th><th scope="col">Choice</th><th scope="col">Prob.</th><th scope="col">Check</th><th scope="col" aria-label="Open"></th></tr></thead>
          <tbody>
            <tr v-for="item in history" :key="item.id">
              <td>{{ utcMinute(item.decision_time).replace(' UTC', '') }}</td><td>{{ item.interval }}</td>
              <td>{{ item.proposal ?? '—' }}</td><td>{{ percent(item.probability) || '—' }}</td><td>{{ item.status }}</td>
              <td><button type="button" class="mini" :aria-label="`Open assessment from ${utcMinute(item.decision_time)}`" @click="openEarlier(item)">Open</button></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </section>
</template>

<style scoped>
.ask-steps { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 0 0 10px; padding: 6px 8px; list-style: none; border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); font: .74rem/1.5 var(--term-mono, ui-monospace, monospace); color: var(--term-text-muted, #52606d); }
.ask-steps li { display: inline-flex; align-items: center; gap: 6px; }
.step-mark { width: 8px; height: 8px; border-radius: 50%; border: 1px solid currentColor; }
.ask-steps [data-state="done"] .step-mark { background: var(--term-pos, #15803d); border-color: var(--term-pos, #15803d); }
.ask-steps [data-state="active"] { color: var(--term-text, #111827); font-weight: 600; }
.ask-steps [data-state="active"] .step-mark { background: var(--term-accent, #1d4ed8); border-color: var(--term-accent, #1d4ed8); }
.ask-steps [data-state="failed"] { color: var(--term-neg, #b91c1c); }
.ask-steps [data-state="failed"] .step-mark { background: var(--term-neg, #b91c1c); }
.ask-steps [data-state="pending"], .ask-steps [data-state="reused"] { opacity: .6; }
.step-time { font-variant-numeric: tabular-nums; color: var(--term-text-dim, #6b7280); }
.assessment-card { display: grid; gap: 8px; margin: 0 0 12px; padding: 10px 12px; border: 1px solid var(--term-border-strong, #b4c0ca); border-left-width: 3px; border-radius: var(--term-radius, 3px); background: var(--term-surface, #fff); }
.assessment-card[data-proposal="buy"] { border-left-color: var(--term-buy, #15803d); }
.assessment-card[data-proposal="sell"], .assessment-card[data-proposal="close"] { border-left-color: var(--term-sell, #c62828); }
.assessment-card :deep(.assessment-summary) { margin: 0; }
.card-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(92px, 1fr)); gap: 6px 12px; margin: 0; }
.card-grid div { min-width: 0; }
.card-grid dt { font: 700 .64rem/1.4 var(--term-mono, ui-monospace, monospace); letter-spacing: .07em; text-transform: uppercase; color: var(--term-text-dim, #6b7280); }
.card-grid dd { margin: 0; font: .86rem/1.4 var(--term-mono, ui-monospace, monospace); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.card-proposal { font-weight: 700; text-transform: uppercase; }
.card-grid [data-valid="false"] { color: var(--term-warn, #b45309); }
.card-grid [data-state="stale"] { color: var(--term-warn, #b45309); }
.card-evidence, .card-compare { margin: 0; font-size: .84rem; line-height: 1.45; }
.card-compare { color: var(--term-text-muted, #52606d); }
.card-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.card-actions button, .mini { padding: 3px 10px; font-size: .78rem; border-radius: var(--term-radius, 3px); }
.earlier-note { margin: 0 0 8px; font-size: .84rem; color: var(--term-warn, #b45309); display: flex; align-items: center; gap: 8px; }
.role-details > summary { cursor: pointer; font-weight: 600; margin: 6px 0; }
.recent-assessments { margin-top: 14px; }
.recent-assessments h3 { margin: 0 0 6px; font-size: .9rem; }
.recent-assessments h3 small { font-weight: 400; color: var(--term-text-dim, #6b7280); }
.recent-assessments table { width: 100%; border-collapse: collapse; font: .76rem/1.4 var(--term-mono, ui-monospace, monospace); font-variant-numeric: tabular-nums; }
.recent-assessments th, .recent-assessments td { padding: 3px 6px; border-bottom: 1px solid var(--term-border, #d5dce2); text-align: left; }
.recent-assessments th { font-size: .66rem; letter-spacing: .06em; text-transform: uppercase; color: var(--term-text-dim, #6b7280); }
</style>
