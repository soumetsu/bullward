<script setup>
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { startVoice } from '../geminiVoice'
import { askChartAgent } from '../chartCapture'
import ChartAssessment from './ChartAssessment.vue'
import FrozenChartCapture from './FrozenChartCapture.vue'

const props = defineProps({
  book: String, portfolioName: String, voiceFrame: Function,
  profile: String, ticker: String, visible: Boolean, mode: String, paper: Object,
  canAssess: Boolean, currentChart: Function, applyAssessment: Function, voiceChart: Function,
})
const emit = defineEmits(['new-chat', 'close'])
const storageKey = 'invest-chart-chat-v1'
const transcriptLimit = 30
const replyContextLimit = 12

const archiveKey = 'bullward-chats:' + (props.profile || 'default')
const warning = ref('')
const suggestions = [
  ['Explain the rules', 'How do the moving averages trigger a buy or sell in this app?'],
  ['Hold or wait?', 'What is the difference between HOLD and WAIT in this strategy?'],
  ['Assess this chart', 'Run a fresh decision on the current chart and explain the result.'],
  ['Compare assessments', 'Run a new decision and compare it with the previous assessment in this chat.'],
]
function load(store, key) {
  try { return JSON.parse(window[store].getItem(key)) } catch { return null }
}
function blank() { return { id: crypto.randomUUID(), messages: [] } }
const saved = load('localStorage', archiveKey)
const chats = ref(Array.isArray(saved) ? saved : [])
const legacy = load('sessionStorage', storageKey)
const activeId = load('sessionStorage', archiveKey)
const restored = chats.value.find(item => item.id === activeId) ??
  (legacy?.id && Array.isArray(legacy.messages) ? legacy : activeId ? { id: activeId, messages: [] } : chats.value[0] ?? blank())
const conversationId = ref(restored.id)
const question = ref('')
const messages = ref(restored.messages)
const historyOpen = ref(false)
const busy = ref(false)
const exporter = ref(null)
const transcript = ref(null)
let pending
const toolLabels = { read_decision_rules: 'Decision rules', assess_current_chart: 'Chart assessment', read_workstation: 'Workstation data' }
const speaking = ref(false)
const voiceStatus = ref('')
let endVoice, turn
function disconnect() { endVoice?.() }
watch([() => props.visible, () => props.ticker, () => props.mode, () => props.paper?.run.id, () => props.book], disconnect)
window.addEventListener('pagehide', disconnect)
onBeforeUnmount(() => {
  pending?.abort()
  disconnect()
  window.removeEventListener('pagehide', disconnect)
})

function recordSpeech(event) {
  if (event.lookup) voiceStatus.value = 'Microphone on · ' + event.lookup + (event.failed ? ' unavailable' : ' checked')
  const heard = event.inputTranscription?.text || ''
  const reply = event.outputTranscription?.text || ''
  if (heard || reply) {
    if (!turn) {
      messages.value = [...messages.value, { question: '', answer: '', voice: true }].slice(-transcriptLimit)
      turn = messages.value.at(-1)
    }
    turn.question += heard
    turn.answer += reply
    save()
    nextTick(() => { if (transcript.value) transcript.value.scrollTop = transcript.value.scrollHeight })
  }
  if (event.interrupted || event.turnComplete) turn = null
}

function toggleVoice() {
  if (speaking.value) return disconnect()
  const paper = props.paper
  const context = {
    profile_id: props.profile, book: props.book,
    ticker: props.ticker, mode: props.mode, chart: props.voiceChart(),
    recent: messages.value.slice(-6).map(m => ({
      question: m.question.slice(0, 600), answer: m.answer?.slice(0, 900),
      assessment: m.assessment?.explanation?.slice(0, 500),
    })),
    paper: paper && {
      symbol: paper.run.symbol, enabled: paper.run.enabled, account: paper.account,
      outcomes: paper.jobs.slice(0, 4).map(({ candle, scanner, proposal, verdict, status, reason, fill_price, quantity }) =>
        ({ candle, scanner, proposal, verdict, status, reason, fill_price, quantity })),
    },
  }
  speaking.value = true
  voiceStatus.value = 'Connecting microphone to Gemini…'
  endVoice = startVoice(context, (active, message) => {
    speaking.value = active
    voiceStatus.value = message
    if (!active) turn = null
  }, recordSpeech, props.voiceFrame)
}

function save() {
  if (messages.value.length) {
    const existing = chats.value.find(item => item.id === conversationId.value)
    const entry = { id: conversationId.value, messages: messages.value, ticker: props.ticker,
      title: messages.value[0].voice ? messages.value[0].question.trim().slice(0, 100) || 'Voice conversation'
        : existing?.title || messages.value[0].question, updated: Date.now() }
    const stored = load('localStorage', archiveKey)
    const recent = Array.isArray(stored) && !warning.value ? stored : chats.value
    const others = recent.filter(item => item.id !== entry.id)
    chats.value = [entry, ...others].slice(0, 20)
  }
  try {
    sessionStorage.setItem(archiveKey, JSON.stringify(conversationId.value))
    localStorage.setItem(archiveKey, JSON.stringify(chats.value))
    sessionStorage.removeItem(storageKey)
    warning.value = ''
  } catch { warning.value = 'Browser storage is unavailable or full. Recent changes may only last until refresh.' }
}
if (legacy?.messages && restored === legacy) save()

async function selectChat(item) {
  if (busy.value) return
  disconnect()
  conversationId.value = item.id
  messages.value = item.messages
  question.value = ''
  historyOpen.value = false
  try { sessionStorage.setItem(archiveKey, JSON.stringify(item.id)) } catch { warning.value = 'Could not remember this selection.' }
  emit('new-chat')
  await nextTick()
  if (transcript.value) transcript.value.scrollTop = transcript.value.scrollHeight
}

async function send(text = question.value) {
  const message = text.trim()
  if (!message || busy.value || speaking.value) return
  const chart = props.currentChart()
  const history = messages.value.flatMap(entry => [
    ...(entry.question.trim() ? [{ role: 'user', content: entry.question.slice(0, 2400) }] : []),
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
      conversation_id: conversationId.value, history, profile_id:props.profile, book:props.book, ticker:props.ticker || '',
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
  <Teleport to="body"><FrozenChartCapture ref="exporter" /></Teleport>
  <section id="chart-agent-chat" :data-conversation="conversationId" aria-labelledby="chart-agent-title">
    <div class="history" :class="{ expanded: historyOpen }">
      <button class="primary" :disabled="busy" @click="selectChat(blank())">New chat</button>
      <strong>Recent chats</strong>
      <small v-if="!chats.length">Your conversations will appear here.</small>
      <button v-for="item in chats" :key="item.id" class="saved-chat" :title="item.title"
              :aria-current="item.id === conversationId ? 'true' : undefined" :disabled="busy" @click="selectChat(item)">
        <span>{{ item.title }}</span><small>{{ item.ticker }} {{ new Date(item.updated).toLocaleString() }}</small>
      </button>
    </div>
    <div class="conversation">
    <div class="chart-chat-heading">
      <button class="mobile-history" :aria-expanded="historyOpen" @click="historyOpen = !historyOpen">Chats</button>
      <h2 id="chart-agent-title">{{ mode === 'Workspace' ? 'Chat' : 'Chart chat' }} <small>{{ ticker }}</small></h2>
      <button aria-label="Close chat" title="Close chat" @click="emit('close')">&#215;</button>
    </div>
    <p v-if="warning" role="alert">{{ warning }}</p>
    <div ref="transcript" class="chart-chat-messages" role="log" aria-label="Chart chat messages">
      <div v-if="!messages.length" class="starters">
        <h3>What would you like to explore?</h3>
        <button v-for="[label, prompt] in suggestions.slice(0, canAssess ? 4 : 2)" :key="label"
                @click="question = prompt; $refs.composer.focus()">{{ label }} <span aria-hidden="true">&#8599;</span></button>
        <small v-if="!canAssess">For an assessment, select a completed live candle or open Replay.</small>
      </div>
      <article v-for="(message, index) in messages" :key="index">
        <p v-if="message.question"><strong>You</strong> · {{ message.question }}</p>
        <p v-if="message.answer"><strong>{{ message.voice ? 'Gemini voice' : 'Assistant' }}</strong> · {{ message.answer }}</p>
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
    <div class="voice-bar">
      <button :disabled="busy" :aria-pressed="speaking" @click="toggleVoice">{{ speaking ? 'End voice' : 'Start Gemini voice' }}</button>
      <small role="status">{{ voiceStatus }}</small>
      <small>Text and voice can read paper portfolios (selected · {{ portfolioName }}), Webull quotes and minute bars.
        Live chart and Replay can share chart images and readings. Gemini receives audio and recent chat.
        Voice chart inspection uses an additional Gemini vision call. Provider charges may apply.
        Transcripts stay in history. Neither assistant can place orders.</small>
    </div>
    <form class="composer" @submit.prevent="send()">

      <input ref="composer" aria-label="Message chart assistant" id="chart-agent-question" v-model="question" maxlength="1200" :placeholder="mode==='Workspace' ? 'Ask about the workstation or strategy…' : 'Ask about the chart or strategy…'" required>
      <button class="primary" :disabled="busy || speaking || !question.trim()">Send</button>
    </form>
    </div>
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
#chart-agent-chat { height: 100%; display: grid; grid-template-columns: 205px minmax(0, 1fr); color: #183932; }
.history { background: #f2f6f3; border-right: 1px solid #dae5df; padding: 18px 12px; overflow: auto; display: flex; flex-direction: column; gap: 6px; }
.history strong { margin: 22px 8px 6px; font-size: .8rem; }
.saved-chat { text-align: left; background: transparent; border-color: transparent; padding: 10px; min-width: 0; }
.saved-chat span { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.saved-chat small, h2 small { color: #506b64; font-weight: 400; font-size: .78rem; }
.saved-chat:hover, .saved-chat[aria-current] { background: #dcece4; }
.conversation { display: flex; flex-direction: column; min-height: 0; min-width: 0; }
.voice-bar { padding: .5rem .85rem; display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; }
.voice-bar small:last-child { flex-basis: 100%; line-height: 1.35; }
.voice-bar button[aria-pressed="true"] { background: #a12836; color: white; }
.chart-chat-heading { padding: 16px 20px; border-bottom: 1px solid #e3ebe6; }
h2 { margin: 0; font-size: 1.15rem; }
h2 small { margin-left: 8px; }
.chart-chat-heading button { font-size: 1.35rem; padding: 4px 10px; }
.chart-chat-messages { flex: 1; max-height: none; padding: 20px; align-content: start; }
.starters { display: grid; gap: 10px; margin: clamp(12px, 10vh, 110px) auto 0; width: min(100%, 350px); }
.starters h3 { font-size: 1.4rem; line-height: 1.25; margin: 0 0 12px; }
.starters button { display: flex; justify-content: space-between; text-align: left; padding: 14px 16px; border-radius: 12px; }
.starters span { color: #367862; }
article { min-width: 0; line-height: 1.5; }
article > p:first-child { background: #eff6f2; border-radius: 14px 14px 2px 14px; padding: 10px 14px; margin-left: 10%; }
.composer { display: flex; gap: 8px; padding: 14px 16px max(16px, env(safe-area-inset-bottom)); border-top: 1px solid #dae5df; }
.composer input { padding: 12px; border-radius: 12px; }
.primary { background: #16584b; color: white; border-radius: 10px; }
.primary:hover:enabled { background: #103f36; color: white; }
.mobile-history { display: none; }
@media (max-width: 560px) {
  #chart-agent-chat { grid-template-columns: minmax(0, 1fr); }
  .chart-chat-heading .mobile-history { display: block; font-size: .85rem; }
  .history { display: none; }
  .history.expanded { display: flex; position: absolute; z-index: 1; top: 70px; bottom: 0; left: 0; width: min(270px, 85vw); box-shadow: 4px 8px 18px #18393225; }
}
</style>
