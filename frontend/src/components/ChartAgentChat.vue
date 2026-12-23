<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { buildExplainQuestion, isExplainQuestion } from '../explain'
import { askChartAgent } from '../chartCapture'
import { DATA_DISCLOSURE, replyLabel } from '../aiProviders'
import {
  breakerReopenDelayMs, cleanTitle, elapsedText, followUps, groupChats, historyTurns, knownTickers, loadDraft, providerChip, routeDetails,
  saveDraft, toolSummary,
} from '../chatView'
import { routeHref } from '../routes'
import ChartAssessment from './ChartAssessment.vue'
import FrozenChartCapture from './FrozenChartCapture.vue'
import MarkdownText from './MarkdownText.vue'

const props = defineProps({
  book: String, portfolioName: String,
  profile: String, ticker: String, visible: Boolean, mode: String, paper: Object,
  // LIVE: terms and rules only. No profile, portfolio, chart or earlier message goes with a question.
  explainOnly: Boolean,
  canAssess: Boolean, currentChart: Function, applyAssessment: Function,
})
const emit = defineEmits(['new-chat', 'close', 'open-ticker'])
const storageKey = 'invest-chart-chat-v1'
const transcriptLimit = 30
const replyContextLimit = 12

// LIVE keeps its own conversations and draft, so a paper chat never opens there or the other way round.
const owner = (props.explainOnly ? 'live:' : '') + (props.profile || 'default')
const archiveKey = 'bullward-chats:' + owner
const warning = ref('')
const rules = props.explainOnly ? ['buying power', 'settled cash', 'connection state', 'price source']
  .map(term => ['What is ' + term + '?', buildExplainQuestion(term, 'LIVE accounts')]) : [
  ['Explain the rules', 'How do the moving averages trigger a buy or sell in this app?'],
  ['Hold or wait?', 'What is the difference between HOLD and WAIT in this strategy?'],
]
function load(store, key) {
  try { return JSON.parse(window[store].getItem(key)) } catch { return null }
}
function blank() { return { id: crypto.randomUUID(), messages: [] } }
const saved = load('localStorage', archiveKey)
const chats = ref(Array.isArray(saved) ? saved : [])
const legacy = props.explainOnly ? null : load('sessionStorage', storageKey)
const activeId = load('sessionStorage', archiveKey)
const restored = chats.value.find(item => item.id === activeId) ??
  (legacy?.id && Array.isArray(legacy.messages) ? legacy : activeId ? { id: activeId, messages: [] } : chats.value[0] ?? blank())
const conversationId = ref(restored.id)
const question = ref(loadDraft(localStorage, props.explainOnly ? owner : props.profile))
const messages = ref(restored.messages)
const historyOpen = ref(false)
const historyQuery = ref('')
const renaming = ref(null)
const renameText = ref('')
const confirmDelete = ref(null)
const busy = ref(false)
const stage = ref('')
const startedAt = ref(0)
const now = ref(Date.now())
const copied = ref(-1)
const attachChart = ref(true)
const aiSettings = ref(null)
let disposedChat = false
const exporter = ref(null)
const transcript = ref(null)
const composer = ref(null)
let pending
let requestTimer
let copyTimer
const toolLabels = { read_decision_rules: 'Decision rules', assess_current_chart: 'Chart assessment', read_workstation: 'Workstation data' }

const groups = computed(() => groupChats(chats.value, historyQuery.value, now.value))
const tickers = computed(() => knownTickers({ ticker: props.ticker, messages: messages.value }))
const chip = computed(() => providerChip(aiSettings.value))
const chartAttached = computed(() => props.canAssess && attachChart.value)
const suggestions = computed(() => props.explainOnly ? [] : followUps({
  ticker: props.ticker, portfolioName: props.portfolioName, canAssess: props.canAssess,
  chartAttached: attachChart.value, last: messages.value.at(-1) ?? null, messages: messages.value,
}))
const starters = computed(() => [...rules, ...suggestions.value].slice(0, props.canAssess ? 5 : 4))
const waitingLabel = computed(() => stage.value === 'chart' ? 'Freezing the chart'
  : `Waiting for ${chip.value?.label.split(' → ')[0] ?? 'the chart assistant'}`)

let settingsTimer
async function refreshSettings() {
  clearTimeout(settingsTimer)
  try { aiSettings.value = await requestJson('/api/ai/providers') } catch { aiSettings.value = null }
  // A paused provider (for example after an OpenAI 429 with Retry-After) is read again when its pause ends, so the
  // route chip never keeps showing a pause that is over.
  const waitMs = breakerReopenDelayMs(aiSettings.value)
  if (waitMs !== null && !disposedChat) settingsTimer = setTimeout(refreshSettings, waitMs)
}
onMounted(refreshSettings)
watch(() => props.visible, value => { if (value) refreshSettings() })
watch(question, value => saveDraft(localStorage, props.explainOnly ? owner : props.profile, value))
onBeforeUnmount(() => {
  disposedChat = true
  clearTimeout(settingsTimer)
  pending?.abort()
  clearInterval(requestTimer)
  clearTimeout(copyTimer)
})

function chatTitle(existing) {
  const first = messages.value.find(item => item.question?.trim())
  if (messages.value[0].voice) return messages.value[0].question.trim().slice(0, 100) || 'Voice conversation'
  if (existing?.title) return existing.title
  if (first) return cleanTitle(first.question)
  const symbol = messages.value[0].assessment?.facts?.symbol
  return symbol ? `${symbol} assessment` : 'Conversation'
}

function save() {
  if (messages.value.length) {
    const existing = chats.value.find(item => item.id === conversationId.value)
    const entry = { id: conversationId.value, messages: messages.value, ticker: props.ticker || existing?.ticker,
      title: chatTitle(existing), updated: Date.now() }
    const stored = load('localStorage', archiveKey)
    const recent = Array.isArray(stored) && !warning.value ? stored : chats.value
    const others = recent.filter(item => item.id !== entry.id)
    chats.value = [entry, ...others].slice(0, 20)
  }
  persist()
}

function persist() {
  try {
    sessionStorage.setItem(archiveKey, JSON.stringify(conversationId.value))
    localStorage.setItem(archiveKey, JSON.stringify(chats.value))
    sessionStorage.removeItem(storageKey)
    warning.value = ''
  } catch { warning.value = 'Browser storage is unavailable or full. Recent changes may only last until refresh.' }
}
if (legacy?.messages && restored === legacy) save()

async function scrollToEnd() {
  await nextTick()
  if (transcript.value) transcript.value.scrollTop = transcript.value.scrollHeight
}

async function selectChat(item) {
  if (busy.value) return
  conversationId.value = item.id
  messages.value = item.messages
  historyOpen.value = false
  renaming.value = confirmDelete.value = null
  try { sessionStorage.setItem(archiveKey, JSON.stringify(item.id)) } catch { warning.value = 'Could not remember this selection.' }
  emit('new-chat')
  await scrollToEnd()
}

async function startRename(item) {
  confirmDelete.value = null
  renaming.value = item.id
  renameText.value = item.title
  await nextTick()
  document.getElementById('chat-rename-' + item.id)?.select()
}

function commitRename(item) {
  if (renaming.value !== item.id) return
  const title = cleanTitle(renameText.value)
  renaming.value = null
  if (!title || title === item.title) return
  chats.value = chats.value.map(entry => entry.id === item.id ? { ...entry, title } : entry)
  persist()
}

function remove(item) {
  if (busy.value) return
  if (confirmDelete.value !== item.id) {
    confirmDelete.value = item.id
    return
  }
  confirmDelete.value = null
  chats.value = chats.value.filter(entry => entry.id !== item.id)
  if (item.id === conversationId.value) {
    const next = blank()
    conversationId.value = next.id
    messages.value = next.messages
    emit('new-chat')
  }
  persist()
}

function fill(prompt) {
  question.value = prompt
  focusInput()
}

async function focusInput() {
  await nextTick()
  composer.value?.focus()
  autosize()
}

function autosize() {
  const area = composer.value
  if (!area) return
  area.style.height = 'auto'
  area.style.height = Math.min(area.scrollHeight + area.offsetHeight - area.clientHeight, 160) + 'px'
}

function onEnter(event) {
  if (event.isComposing) return
  event.preventDefault()
  send()
}

async function copyAnswer(text, index) {
  try {
    await navigator.clipboard.writeText(text)
    copied.value = index
    clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copied.value = -1 }, 1500)
  } catch {
    warning.value = 'Copy failed: the browser blocked clipboard access.'
  }
}

function openTicker(symbol, event) {
  emit('open-ticker', symbol, event)
}

function cancel() {
  if (!pending) return
  pending.cancelledByUser = true
  pending.abort()
}

let lastFrozenRequest = null

function retry(index) {
  const entry = messages.value[index]
  if (busy.value || !entry?.question) return
  messages.value = messages.value.filter((_, position) => position !== index)
  send(entry.question, entry.requestId)
}

/** Add an Ask about chart result to this conversation as context (never as assessment evidence). */
async function discuss(decision, context) {
  if (busy.value || !decision) return false
  messages.value = [...messages.value, { question: '', shared: true, assessment: decision, context }].slice(-transcriptLimit)
  save()
  await scrollToEnd()
  focusInput()
  return true
}

function explain(text, canSend) {
  if (canSend && !busy.value) {
    send(text)
  } else {
    question.value = text
    nextTick(() => {
      autosize()
      focusInput()
    })
  }
}

async function send(text = question.value, requestId = crypto.randomUUID()) {
  const message = text.trim()
  if (!message || busy.value) return
  const explanation = props.explainOnly || isExplainQuestion(message)
  const chart = !explanation && chartAttached.value ? props.currentChart() : { selection: null }
  const frozen = !explanation && lastFrozenRequest?.id === requestId ? lastFrozenRequest.frozen : null
  const context = explanation ? {} : {
    conversation_id: conversationId.value, history: historyTurns(messages.value, replyContextLimit),
    profile_id: props.profile, book: props.book, ticker: props.ticker || '',
  }
  const controller = new AbortController()
  pending = controller
  if (text === question.value) question.value = ''
  busy.value = true
  stage.value = ''
  startedAt.value = now.value = Date.now()
  clearInterval(requestTimer)
  requestTimer = setInterval(() => { now.value = Date.now() }, 200)
  messages.value = [...messages.value, { question: message, requestId }].slice(-transcriptLimit)
  const index = messages.value.length - 1
  nextTick(autosize)
  scrollToEnd()
  try {
    const reply = await askChartAgent(message, chart.selection, exporter.value.take, controller.signal, {
      request_id: requestId, ...context,
    }, value => { stage.value = value }, {
      frozen, onFrozen: capture => { lastFrozenRequest = { id: requestId, frozen: capture } },
    })
    controller.signal.throwIfAborted()
    const assessment = reply.tools?.assess_current_chart
    const applied = assessment && reply.frozen && props.applyAssessment(chart, reply.frozen, assessment)
    messages.value[index] = {
      question: message, answer: reply.answer, tools: reply.tools, assessment, comparison: reply.comparison,
      provider: reply.provider, model: reply.model, fallback: Boolean(reply.fallback),
      fallback_reason: reply.fallback_reason ?? null, est_cost_usd: reply.est_cost_usd ?? null,
      error: reply.error || (assessment?.status === 'missing_capture' ? reply.captureError || assessment.explanation : ''),
      clarification: !reply.error && reply.answer && !Object.keys(reply.tools ?? {}).length,
      priorChart: Boolean(assessment?.capture && !applied),
      elapsed_ms: Date.now() - startedAt.value,
    }
    lastFrozenRequest = null
  } catch (error) {
    if (controller.cancelledByUser) {
      messages.value[index] = { question: message, requestId, cancelled: true,
        error: 'Cancelled. A provider call that already started may still finish and be billed.' }
    } else if (!controller.signal.aborted) {
      messages.value[index] = { question: message, requestId, error: error.message }
    }
  } finally {
    pending = null
    busy.value = false
    stage.value = ''
    clearInterval(requestTimer)
    if (!controller.signal.aborted || controller.cancelledByUser) {
      save()
      refreshSettings()
      await scrollToEnd()
      if (props.visible) focusInput()
    }
  }
}

defineExpose({ discuss, explain, focusInput })
</script>

<template>
  <Teleport to="body"><FrozenChartCapture ref="exporter" /></Teleport>
  <section id="chart-agent-chat" :data-conversation="conversationId" aria-labelledby="chart-agent-title">
    <div class="history" :class="{ expanded: historyOpen }">
      <button class="primary" :disabled="busy" @click="selectChat(blank())">New chat</button>
      <input v-model="historyQuery" class="history-search" type="search" aria-label="Search chats" placeholder="Search chats" @keydown.esc.stop="historyQuery = ''">
      <strong>Recent chats</strong>
      <small v-if="!chats.length">Your conversations will appear here.</small>
      <small v-else-if="!groups.length">No chats match “{{ historyQuery }}”.</small>
      <section v-for="group in groups" :key="group.label" class="history-group" :aria-label="group.label">
        <p class="history-day">{{ group.label }}</p>
        <div v-for="item in group.items" :key="item.id" class="saved-row" :class="{ current: item.id === conversationId }">
          <form v-if="renaming === item.id" class="rename" @submit.prevent="commitRename(item)">
            <input :id="'chat-rename-' + item.id" v-model="renameText" maxlength="100" aria-label="Chat title"
                   @keydown.esc.stop="renaming = null" @blur="commitRename(item)">
          </form>
          <button v-else class="saved-chat" :title="item.title"
                  :aria-current="item.id === conversationId ? 'true' : undefined" :disabled="busy" @click="selectChat(item)">
            <span>{{ item.title }}</span><small>{{ item.ticker }} {{ new Date(item.updated).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) }}</small>
          </button>
          <div v-if="renaming !== item.id" class="saved-tools">
            <button type="button" class="mini" :aria-label="'Rename chat: ' + item.title" title="Rename" @click="startRename(item)">Rename</button>
            <button type="button" class="mini" :class="{ danger: confirmDelete === item.id }" :disabled="busy"
                    :aria-label="(confirmDelete === item.id ? 'Confirm delete chat: ' : 'Delete chat: ') + item.title"
                    :title="confirmDelete === item.id ? 'Click again to delete' : 'Delete'" @click="remove(item)"
                    @blur="confirmDelete === item.id && (confirmDelete = null)">{{ confirmDelete === item.id ? 'Confirm' : 'Delete' }}</button>
          </div>
        </div>
      </section>
    </div>
    <div class="conversation">
    <div class="chart-chat-heading">
      <button class="mobile-history" :aria-expanded="historyOpen" @click="historyOpen = !historyOpen">Chats</button>
      <h2 id="chart-agent-title">{{ mode === 'Workspace' ? 'Chat' : 'Chart chat' }} <small>{{ ticker }}</small></h2>
      <button aria-label="Close chat" title="Close chat (Esc)" @click="emit('close')">&#215;</button>
    </div>
    <div class="chat-context" aria-label="What the chat can see">
      <span v-if="explainOnly" class="chip" title="Nothing about your accounts or the chart is sent">LIVE · explains only</span>
      <span v-else class="chip" title="Chart ticker and data mode sent with each question">{{ mode }}<template v-if="ticker"> · {{ ticker }}</template></span>
      <span v-if="portfolioName" class="chip" title="Paper portfolio the chat may read">Portfolio · {{ portfolioName }}</span>
      <button v-if="canAssess" type="button" class="chip chip-toggle" :aria-pressed="attachChart" :disabled="busy"
              title="Attach a frozen copy of the current chart to each question. Assessments need it."
              @click="attachChart = !attachChart">Chart · {{ attachChart ? 'attached' : 'off' }}</button>
      <span v-else-if="!explainOnly" class="chip chip-muted" title="Select a completed live candle or open Replay to attach a chart">Chart · none</span>
      <a v-if="chip" class="chip" :class="{ 'chip-warn': chip.warn }" :href="routeHref('profile')" :title="chip.title"
         data-testid="chat-provider-chip">AI · {{ chip.label }}<template v-if="chip.note"> · {{ chip.note }}</template></a>
    </div>
    <p v-if="warning" role="alert">{{ warning }}</p>
    <div ref="transcript" class="chart-chat-messages" role="log" aria-label="Chart chat messages">
      <div v-if="!messages.length" class="starters">
        <h3>What would you like to explore?</h3>
        <button v-for="[label, prompt] in starters" :key="label"
                @click="fill(prompt)">{{ label }} <span aria-hidden="true">&#8599;</span></button>
        <small v-if="!canAssess && !explainOnly">For an assessment, select a completed live candle or open Replay.</small>
      </div>
      <article v-for="(message, index) in messages" :key="index" :class="{ shared: message.shared }">
        <p v-if="message.question"><strong>You</strong> · {{ message.question }}</p>
        <p v-if="message.shared" class="shared-note"><strong>Shared from Ask about chart</strong> · context for follow-up questions</p>
        <div v-if="message.answer" class="answer">
          <div class="answer-head">
            <strong class="reply-provider" :title="message.model || undefined">{{ replyLabel(message) }}</strong>
            <span v-if="routeDetails(message)" class="route-details" data-testid="chat-route-details">{{ routeDetails(message) }}</span>
            <span v-if="message.elapsed_ms" class="route-details">{{ elapsedText(message.elapsed_ms) }}</span>
            <button type="button" class="mini copy" :aria-label="copied === index ? 'Copied' : 'Copy answer'"
                    @click="copyAnswer(message.answer, index)">{{ copied === index ? 'Copied' : 'Copy' }}</button>
          </div>
          <MarkdownText :text="message.answer" :tickers="tickers" @ticker="openTicker" />
        </div>
        <p v-if="message.error" role="alert" class="chat-error">{{ message.error }}
          <button v-if="index === messages.length - 1 && message.question" type="button" class="mini" :disabled="busy"
                  @click="retry(index)">Retry</button></p>
        <ChartAssessment v-if="message.assessment" :decision="message.assessment" />
        <p v-if="message.priorChart" class="muted">This result is for the earlier chart.</p>
        <div v-if="!explainOnly && message.clarification && index === messages.length - 1" class="chart-chat-actions">
          <button type="button" :disabled="busy" @click="send('Explain the decision rules for this question: ' + message.question)">Explain the rule</button>
          <button type="button" :disabled="busy || !chartAttached" @click="send('Assess the current chart.')">Assess current chart</button>
        </div>
        <details v-for="(result, tool) in message.tools" :key="tool" class="tool-result" :class="{ 'tool-error': toolSummary(tool, result).error }">
          <summary><span class="tool-label">{{ toolLabels[tool] ?? toolSummary(tool, result).label }}</span>
            <span class="tool-detail">{{ toolSummary(tool, result).detail }}</span> <code>{{ tool }}</code></summary>
          <pre>{{ JSON.stringify(result, null, 2) }}</pre>
        </details>
        <details v-if="message.comparison?.previous" class="tool-result">
          <summary>Earlier assessment used for comparison</summary>
          <pre>{{ JSON.stringify(message.comparison.previous, null, 2) }}</pre>
        </details>
      </article>
    </div>
    <div v-if="messages.length && !busy && suggestions.length" class="chat-followups" aria-label="Suggested follow-ups">
      <button v-for="[label, prompt] in suggestions" :key="label" type="button" class="mini" :title="prompt" @click="fill(prompt)">{{ label }}</button>
    </div>
    <div v-if="busy" class="chat-pending" role="status">
      <span class="pulse" aria-hidden="true"></span>
      <span>{{ waitingLabel }}…</span>
      <span class="route-details">{{ elapsedText(now - startedAt) }}</span>
      <button type="button" class="mini" @click="cancel">Cancel</button>
    </div>
    <p v-if="explainOnly" class="chat-disclosure" data-testid="live-chat-note">Explains terms and rules. Your accounts, holdings and chart are not shared; what you type goes to DeepSeek or OpenAI. Do not type balances, account numbers or personal details: DeepSeek is hosted in China.</p>
    <template v-else>
    <p class="chat-disclosure">Typed chat goes to DeepSeek, with OpenAI as fallback. DeepSeek reads the chart as data;
      the OpenAI fallback and Assess current chart also receive the chart image. Chat can read paper portfolios
      (selected · {{ portfolioName }}), Webull quotes and minute bars. Provider charges may apply. Chat cannot place orders.</p>
    <p class="chat-disclosure chat-data-note">{{ DATA_DISCLOSURE }}</p>
    </template>
    <form class="composer" @submit.prevent="send()">
      <textarea ref="composer" id="chart-agent-question" v-model="question" rows="1" maxlength="1200" required
                aria-label="Message chart assistant" aria-keyshortcuts="Alt+C" aria-describedby="chat-keys"
                :placeholder="explainOnly ? 'Ask what a term or rule means…' : mode==='Workspace' ? 'Ask about the workstation or strategy…' : 'Ask about the chart or strategy…'"
                @keydown.enter.exact="onEnter" @input="autosize"></textarea>
      <button class="primary" :disabled="busy || !question.trim()">Send</button>
    </form>
    <small id="chat-keys" class="composer-hint">Enter sends · Shift+Enter new line · Esc closes · Alt+C focuses chat · Drafts are kept on this browser</small>
    </div>
  </section>
</template>

<style scoped>
.chart-chat-messages { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; max-height: 32rem; overflow: auto; }
.chart-chat-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
article { padding: 0 0 12px; border-bottom: 1px solid var(--term-border, #dfe6df); }
article > p:not(.assessment-summary) { white-space: pre-wrap; overflow-wrap: anywhere; }
pre { overflow: auto; max-height: 15rem; font-size: .78rem; }
.chart-chat-actions { display: flex; flex-wrap: wrap; gap: 8px; }
textarea { width: min(29rem, 100%); min-width: 0; flex: 1 1 14rem; resize: none; font: inherit; line-height: 1.4; max-height: 160px; }
#chart-agent-chat { height: 100%; display: grid; grid-template-columns: 215px minmax(0, 1fr); color: #183932; }
.history { background: #f2f6f3; border-right: 1px solid #dae5df; padding: 18px 12px; overflow: auto; display: flex; flex-direction: column; gap: 6px; }
.history > strong { margin: 14px 8px 2px; font-size: .8rem; }
.history-search { padding: 6px 8px; font-size: .82rem; border-radius: var(--term-radius, 3px); }
.history-group { display: grid; gap: 2px; }
.history-day { margin: 8px 8px 2px; font: 700 .66rem/1.4 var(--term-mono, ui-monospace, monospace); letter-spacing: .08em; text-transform: uppercase; color: var(--term-text-dim, #6b7280); }
.saved-row { position: relative; border-radius: 6px; }
.saved-row:hover, .saved-row.current { background: var(--term-hover, #edf1f5); }
.saved-chat { width: 100%; text-align: left; background: transparent; border-color: transparent; padding: 8px 10px; min-width: 0; }
.saved-chat span { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.saved-chat small, h2 small { color: #506b64; font-weight: 400; font-size: .74rem; }
.saved-chat:hover, .saved-chat[aria-current] { background: transparent; }
.saved-tools { display: none; gap: 4px; padding: 0 8px 6px; }
.saved-row:hover .saved-tools, .saved-row:focus-within .saved-tools, .saved-row.current .saved-tools { display: flex; }
.rename { padding: 6px; }
.rename input { width: 100%; font-size: .85rem; padding: 4px 6px; }
.mini { padding: 2px 8px; font-size: .72rem; line-height: 1.5; border-radius: var(--term-radius, 3px); }
.mini.danger { color: var(--term-sell, #c62828); border-color: var(--term-sell, #c62828); }
.conversation { display: flex; flex-direction: column; min-height: 0; min-width: 0; }
.chat-context { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 20px; border-bottom: 1px solid var(--term-border, #e3ebe6); }
.chip { display: inline-block; max-width: 100%; padding: 2px 8px; border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); font: .72rem/1.6 var(--term-mono, ui-monospace, monospace); color: var(--term-text-muted, #52606d); background: var(--term-surface, #fff); text-decoration: none; overflow-wrap: anywhere; }
.chip-toggle[aria-pressed="true"] { color: var(--term-accent, #1d4ed8); border-color: var(--term-accent, #1d4ed8); }
.chip-muted { opacity: .75; }
.chip-warn { color: var(--term-warn, #b45309); border-color: var(--term-warn-border, #d97706); background: var(--term-warn-soft, #fffbeb); }
.chat-disclosure { margin: 0; padding: .5rem .85rem; font-size: .78rem; line-height: 1.35; color: var(--term-text-muted, #506b64); }
.chat-disclosure.chat-data-note { padding-top: 0; }
.reply-provider { font-family: var(--term-mono, ui-monospace, monospace); font-size: .78rem; letter-spacing: .03em; }
.answer { display: grid; gap: 4px; min-width: 0; }
.answer-head { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.route-details { font: .72rem var(--term-mono, ui-monospace, monospace); color: var(--term-text-dim, #6b7280); font-variant-numeric: tabular-nums; }
.answer-head .copy { margin-left: auto; }
.shared-note { margin: 0; font-size: .8rem; color: var(--term-text-muted, #52606d); border-left: 3px solid var(--term-accent, #1d4ed8); padding-left: 8px; }
.chat-error { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.tool-result { font-size: .8rem; }
.tool-result summary { cursor: pointer; display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; color: var(--term-text-muted, #52606d); }
.tool-label { font-weight: 600; }
.tool-detail { overflow-wrap: anywhere; }
.tool-result code { font-size: .7rem; opacity: .7; }
.tool-error .tool-label { color: var(--term-warn, #b45309); }
.chat-followups { display: flex; flex-wrap: wrap; gap: 6px; padding: 6px 20px; border-top: 1px solid var(--term-border, #e3ebe6); }
.chat-pending { display: flex; align-items: center; gap: 8px; padding: 6px 20px; border-top: 1px solid var(--term-border, #e3ebe6); font-size: .82rem; }
.pulse { width: 8px; height: 8px; border-radius: 50%; background: var(--term-accent, #1d4ed8); animation: pulse 1s ease-in-out infinite alternate; }
@keyframes pulse { from { opacity: .25 } to { opacity: 1 } }
@media (prefers-reduced-motion: reduce) { .pulse { animation: none; } }
.chart-chat-heading { padding: 14px 20px; border-bottom: 1px solid #e3ebe6; }
h2 { margin: 0; font-size: 1.15rem; }
h2 small { margin-left: 8px; }
.chart-chat-heading button { font-size: 1.35rem; padding: 4px 10px; }
.chart-chat-messages { flex: 1; max-height: none; padding: 16px 20px; align-content: start; }
.starters { display: grid; gap: 8px; margin: clamp(12px, 8vh, 90px) auto 0; width: min(100%, 360px); }
.starters h3 { font-size: 1.3rem; line-height: 1.25; margin: 0 0 10px; }
.starters button { display: flex; justify-content: space-between; text-align: left; padding: 12px 14px; border-radius: 10px; }
.starters span { color: #367862; }
article { min-width: 0; line-height: 1.5; display: grid; gap: 6px; }
article > p:first-child:not(.shared-note) { background: var(--term-surface-alt, #eff6f2); border-radius: 14px 14px 2px 14px; padding: 10px 14px; margin: 0 0 0 10%; }
article > p { margin: 0; }
.composer { display: flex; gap: 8px; padding: 12px 16px 4px; border-top: 1px solid #dae5df; align-items: flex-end; }
.composer textarea { padding: 10px 12px; border-radius: 10px; }
.composer-hint { padding: 0 16px max(10px, env(safe-area-inset-bottom)); font-size: .7rem; color: var(--term-text-dim, #6b7280); }
.primary { background: #16584b; color: white; border-radius: 10px; }
.primary:hover:enabled { background: #103f36; color: white; }
.mobile-history { display: none; }
@media (max-width: 560px) {
  #chart-agent-chat { grid-template-columns: minmax(0, 1fr); }
  .chart-chat-heading .mobile-history { display: block; font-size: .85rem; }
  .history { display: none; }
  .history.expanded { display: flex; position: absolute; z-index: 1; top: 70px; bottom: 0; left: 0; width: min(270px, 85vw); box-shadow: 4px 8px 18px #18393225; }
  .chat-context { padding: 6px 12px; }
  .composer-hint { display: none; }
}
</style>
