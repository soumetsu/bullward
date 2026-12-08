<script setup>
import { nextTick, onBeforeUnmount, ref } from 'vue'
import { askChartAgent } from '../chartCapture'
import ChartAssessment from './ChartAssessment.vue'
import FrozenChartCapture from './FrozenChartCapture.vue'

const props = defineProps({ currentChart: Function, applyAssessment: Function })
const emit = defineEmits(['new-chat'])
const storageKey = 'invest-chart-chat-v1'
const transcriptLimit = 30
const replyContextLimit = 12

function restore() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey))
    if (saved?.id && Array.isArray(saved.messages)) return saved
  } catch { /* Continue with an empty conversation if browser storage is unavailable. */ }
  return { id: crypto.randomUUID(), messages: [] }
}

const restored = restore()
const conversationId = ref(restored.id)
const question = ref('')
const messages = ref(restored.messages)
const busy = ref(false)
const exporter = ref(null)
const transcript = ref(null)
let pending
const toolLabels = { read_decision_rules: 'Decision rules', assess_current_chart: 'Chart assessment' }
onBeforeUnmount(() => pending?.abort())

function save() {
  try {
    sessionStorage.setItem(storageKey, JSON.stringify({ id: conversationId.value, messages: messages.value }))
  } catch { /* Chat remains usable in memory if browser storage is unavailable. */ }
}

function newChat() {
  if (busy.value) return
  conversationId.value = crypto.randomUUID()
  messages.value = []
  question.value = ''
  save()
  emit('new-chat')
}

async function send(text = question.value) {
  const message = text.trim()
  if (!message || busy.value) return
  const chart = props.currentChart()
  const history = messages.value.flatMap(entry => [
    { role: 'user', content: entry.question },
    ...(entry.answer && !entry.assessment ? [{ role: 'assistant', content: entry.answer.slice(0, 2400) }] : []),
  ]).slice(-replyContextLimit)
  const controller = new AbortController()
  pending = controller
  question.value = ''
  busy.value = true
  messages.value = [...messages.value, { question: message }].slice(-transcriptLimit)
  const index = messages.value.length - 1
  try {
    const reply = await askChartAgent(message, chart.selection, exporter.value.take, controller.signal, {
      conversation_id: conversationId.value, history,
    })
    if (controller.signal.aborted) return
    const assessment = reply.tools?.assess_current_chart
    const applied = assessment && reply.frozen && props.applyAssessment(chart, reply.frozen, assessment)
    messages.value[index] = {
      question: message, answer: reply.answer, tools: reply.tools, assessment, comparison: reply.comparison,
      error: reply.error || (assessment?.status === 'missing_capture' ? reply.captureError : ''),
      clarification: !reply.error && reply.answer && !Object.keys(reply.tools ?? {}).length,
      priorChart: Boolean(assessment?.capture && !applied),
    }
  } catch (error) {
    if (!controller.signal.aborted) messages.value[index] = { question: message, error: error.message }
  } finally {
    pending = null
    busy.value = false
    if (!controller.signal.aborted) {
      save()
      await nextTick()
      if (transcript.value) transcript.value.scrollTop = transcript.value.scrollHeight
    }
  }
}
</script>

<template>
  <section id="chart-agent-chat" class="panel tool-panel" aria-labelledby="chart-agent-title">
    <FrozenChartCapture ref="exporter" />
    <div class="chart-chat-heading">
      <h2 id="chart-agent-title">Chart chat</h2>
      <button type="button" :disabled="busy" @click="newChat">New chat</button>
    </div>
    <p v-if="!messages.length" class="muted">New conversation. Ask about a rule or request a fresh chart assessment.</p>
    <div ref="transcript" class="chart-chat-messages" role="log" aria-label="Chart chat messages">
      <article v-for="(message, index) in messages" :key="index">
        <p><strong>You</strong> · {{ message.question }}</p>
        <p v-if="message.answer"><strong>Assistant</strong> · {{ message.answer }}</p>
        <p v-if="message.error" role="alert">{{ message.error }}</p>
        <ChartAssessment v-if="message.assessment" :decision="message.assessment" />
        <p v-if="message.priorChart" class="muted">This result is for the earlier chart.</p>
        <div v-if="message.clarification && index === messages.length - 1" class="chart-chat-actions">
          <button type="button" :disabled="busy" @click="send('Explain the decision rules for this question: ' + message.question)">Explain the rule</button>
          <button type="button" :disabled="busy" @click="send('Assess the current chart.')">Assess current chart</button>
        </div>
        <details v-for="(result, tool) in message.tools" :key="tool">
          <summary>{{ toolLabels[tool] ?? tool }} <code>{{ tool }}</code></summary>
          <pre>{{ JSON.stringify(result, null, 2) }}</pre>
        </details>
        <details v-if="message.comparison?.previous">
          <summary>Earlier assessment used for comparison</summary>
          <pre>{{ JSON.stringify(message.comparison.previous, null, 2) }}</pre>
        </details>
      </article>
    </div>
    <p v-if="busy" role="status">Waiting for the chart assistant…</p>
    <form class="tool-form" @submit.prevent="send()">
      <label for="chart-agent-question">Ask about a rule or this chart</label>
      <input id="chart-agent-question" v-model="question" maxlength="1200" placeholder="What does WAIT mean?" required>
      <button :disabled="busy || !question.trim()">Send</button>
    </form>
  </section>
</template>

<style scoped>
.chart-chat-messages { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; max-height: 32rem; overflow: auto; }
.chart-chat-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
article { padding: 0 0 12px; border-bottom: 1px solid #dfe6df; }
article p:not(.assessment-summary) { white-space: pre-wrap; overflow-wrap: anywhere; }
pre { overflow: auto; max-height: 15rem; }
.chart-chat-actions { display: flex; flex-wrap: wrap; gap: 8px; }
input { width: min(29rem, 100%); min-width: 0; flex: 1 1 14rem; }
</style>
