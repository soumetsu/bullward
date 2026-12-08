<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import PaperAccount from './PaperAccount.vue'
import { savedReplay, saveReplay } from '../replaySession'

const props = defineProps({
  interval: { type: String, required: true },
  automationActive: Boolean,
  automationBusy: Boolean,
})
const emit = defineEmits(['frame', 'context', 'ready', 'busy', 'playing'])
const catalog = ref(null)
const recording = ref(null)
const start = ref('')
const end = ref('')
const observation = ref(null)
const loading = ref(false)
const playing = ref(false)
watch(playing, value => emit('playing', value))
const finished = ref(false)
const hasCandles = ref(false)
const status = ref('')
const error = ref('')
const book = ref('')
const hasOrders = ref(false)
const ordering = ref(false)
let cursor, selection, request, timer

const playbackTime = computed(() => observation.value
  ? new Date(observation.value.source_time_ms).toISOString()
  : '')
const ready = computed(() => Boolean(observation.value && !finished.value && !loading.value && !playing.value && !ordering.value))

async function readJson(url, signal, method = 'GET') {
  const response = await fetch(url, { signal, method, cache: 'no-store' })
  const data = await response.json()
  if (!response.ok) {
    throw new Error(typeof data.detail === 'string' ? data.detail : `Replay request failed (HTTP ${response.status}).`)
  }
  return data
}

function pause() {
  clearTimeout(timer)
  playing.value = false
}

function remember() {
  if (!selection) return
  saveReplay({
    selection, cursor, book: book.value, endDate: end.value,
    playing: playing.value && !props.automationActive,
  })
}

function reset() {
  pause()
  request?.abort()
  request = undefined
  cursor = undefined
  saveReplay(null)
  selection = undefined
  observation.value = null
  finished.value = false
  hasCandles.value = false
  hasOrders.value = false
  ordering.value = false
  loading.value = false
  error.value = ''
  status.value = ''
  emit('frame', [])
  emit('context', null)
}

function selectSymbol() {
  reset()
  const saved = recording.value
  if (!saved) return
  start.value = saved.first_receipt.slice(0, 10)
  end.value = saved.last_receipt.slice(0, 10)
}

function publishContext() {
  emit('context', {
    clock: observation.value.received_at,
    symbol: selection.symbol, source: recording.value.label, start: selection.start, end: end.value, cursor: cursor.id,
    through_id: cursor.throughId, book: hasOrders.value ? book.value : null, runBook: book.value,
  })
}

function orderSubmitted() {
  hasOrders.value = true
  publishContext()
  remember()
}

async function loadCatalog() {
  const pending = new AbortController()
  request = pending
  error.value = ''
  try {
    catalog.value = await readJson('/api/replay/symbols', pending.signal)
    if (request !== pending) return
    const saved = savedReplay()
    recording.value = catalog.value.symbols.find(item =>
      item.symbol === saved?.selection?.symbol && item.source === saved.selection.source)
    if (!recording.value) {
      recording.value = catalog.value.symbols[0] ?? null
      selectSymbol()
      return
    }
    selection = { ...saved.selection, interval: props.interval }
    start.value = selection.start.slice(0, 10)
    end.value = saved.endDate
    cursor = saved.cursor
    book.value = saved.book
    playing.value = saved.playing
    await advance(Boolean(cursor))
  } catch (cause) {
    if (!pending.signal.aborted) error.value = cause.message
  }
}

async function advance(reframe = false) {
  if (!selection || loading.value || (finished.value && !reframe) || ordering.value) return
  if (props.automationBusy && !reframe) {
    if (playing.value) timer = setTimeout(advance, 350)
    return
  }
  const query = new URLSearchParams(selection)
  if (cursor) {
    query.set('after_id', cursor.id)
    query.set('through_id', cursor.throughId)
    query.set('step', reframe ? 'current' : playing.value ? 'minute' : 'receipt')
  }
  const advanceAccount = hasOrders.value && !reframe
  if (advanceAccount || reframe) query.set('book', book.value)
  const pending = new AbortController()
  request = pending
  loading.value = true
  error.value = ''
  try {
    const frame = await readJson(`/api/replay?${query}`, pending.signal, advanceAccount ? 'POST' : 'GET')
    if (request !== pending) return
    observation.value = frame.observation
    hasCandles.value = frame.candles.length > 0
    emit('frame', frame.candles)
    finished.value = frame.done
    if (frame.observation) {
      hasOrders.value = frame.has_account
      cursor = { id: frame.observation.id, throughId: frame.through_id }
      publishContext()
      status.value = frame.done ? 'Replay complete' : ''
    } else {
      reset()
      status.value = 'No recorded observations in this range. Choose dates within the available recording.'
    }
    if (frame.done) pause()
    remember()
  } catch (cause) {
    if (request !== pending) return
    error.value = cause.message
    pause()
    remember()
  } finally {
    if (request === pending) loading.value = false
  }
  if (request === pending && playing.value) timer = setTimeout(advance, 350)
}

function startReplay(play) {
  reset()
  if (!start.value || !end.value || start.value > end.value) {
    error.value = 'Choose a start date on or before the end date.'
    return
  }
  // The API has an exclusive upper bound. Both calendar dates are inclusive in the form.
  const until = new Date(end.value + 'T00:00:00Z')
  until.setUTCDate(until.getUTCDate() + 1)
  book.value = crypto.randomUUID()
  selection = {
    symbol: recording.value.symbol, source: recording.value.source,
    start: start.value + 'T00:00:00Z', end: until.toISOString(), interval: props.interval,
  }
  playing.value = play
  remember()
  advance()
}

function togglePlay() {
  if (playing.value) {
    pause()
  } else if (!observation.value || finished.value) {
    startReplay(true)
  } else {
    playing.value = true
    advance()
  }
  remember()
}

watch(() => props.interval, (interval) => {
  if (!selection) return
  clearTimeout(timer)
  selection.interval = interval
  if (cursor) {
    advance(true)
  }
})
watch(() => props.automationActive, remember)
watch([loading, ordering], ([loading, ordering]) => emit('busy', loading || ordering), { flush: 'sync' })
watch(ready, (available) => emit('ready', available), { immediate: true, flush: 'sync' })
onMounted(loadCatalog)
onBeforeUnmount(() => {
  pause()
  request?.abort()
})
defineExpose({ enablePaperAccount: orderSubmitted })
</script>

<template>
  <section class="panel replay-controls" aria-label="Replay controls">
    <p v-if="error" role="alert">{{ error }} <button v-if="!catalog" @click="loadCatalog">Retry</button></p>
    <p v-if="!catalog && !error" role="status">Loading recorded symbols…</p>
    <template v-if="catalog">
      <p v-if="!catalog.symbols.length" role="status">No recorded observations are available.</p>
      <form v-else @submit.prevent="togglePlay">
        <label v-if="catalog.symbols.length > 1">Recording
          <select v-model="recording" :disabled="automationActive || automationBusy || ordering || loading" @change="selectSymbol">
            <option v-for="item in catalog.symbols" :key="item.source + item.symbol" :value="item">{{ item.symbol }} · {{ item.label }}</option>
          </select>
        </label>
        <label>Start date (UTC)
          <input v-model="start" type="date" required :disabled="automationActive || automationBusy || ordering || loading" @input="reset">
        </label>
        <label>Through date (UTC)
          <input v-model="end" type="date" required :disabled="automationActive || automationBusy || ordering || loading" @input="reset">
        </label>
        <button class="primary-action" type="submit" :disabled="ordering || (!playing && (loading || automationBusy || (finished && automationActive)))">
          {{ playing ? 'Pause' : finished ? 'Play again' : 'Play' }}
        </button>
        <button type="button" :disabled="ordering || loading || playing || automationActive || automationBusy" @click="startReplay(false)">
          {{ observation ? 'Restart replay' : 'Start paused' }}
        </button>
        <span v-if="recording" class="availability">
          {{ recording.symbol }} · {{ recording.label }} · Recorded {{ recording.first_receipt.slice(0, 10) }} to {{ recording.last_receipt.slice(0, 10) }}
        </span>
      </form>
    </template>
    <div v-if="observation" class="replay-progress">
      <button @click="advance()" :disabled="ordering || loading || playing || finished || automationBusy">Next observation</button>
      <dl>
        <div><dt>Source time (UTC)</dt><dd>{{ playbackTime }}</dd></div>
        <div><dt>Recorded receipt (UTC)</dt><dd>{{ observation.received_at }}</dd></div>
      </dl>
      <span v-if="!finished">{{ playing ? 'Playing by recorded minute' : 'Paused' }}</span>
    </div>
    <p v-if="status" role="status">{{ status }}</p>
    <p v-if="observation && !hasCandles" class="muted">No regular-session candle at this point in the replay.</p>
  </section>
  <Teleport defer to="#replay-ledger">
    <PaperAccount v-if="observation" :key="book" :book="book" :symbol="recording.symbol" :cursor="observation.id"
                :locked="loading || playing || automationBusy" :replay-price="observation.price"
                :finished="finished"
                @ordered="orderSubmitted"
                @busy="ordering = $event" />
  </Teleport>
</template>

<style scoped>
.replay-controls { padding: 14px 18px; margin-bottom: 16px; }
.availability, .replay-progress { color: #486255; font-size: 13px; }
.availability { align-self: center; }
.replay-progress { margin-bottom: 0; }
.replay-controls p { margin: 8px 0 0; }
</style>
