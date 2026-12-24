<script setup>
import AutomationBadge from './AutomationBadge.vue'
import { automationCounts } from '../accounts.js'
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { postJson, requestJson } from '../api'
import { marketDays } from '../marketDays'
import { claimLease, releaseLease } from '../pollLease'
import {
  HEARTBEAT_MS, SEVERITY_LABELS, THRESHOLD_EVENT, THRESHOLD_KEY, dueForCheck, exitItems, exitTotal, formatAway,
  formatMoney, presenceUrl, readThreshold, runLabel, runTone, severityClass, toneClass, welcomeUrl,
} from '../welcomeBack'

// Display only: the server computes what automation did while the profile was away.
const props = defineProps({ profile: { type: String, required: true }, portfolios: { type: Array, default: () => [] } })
const byBook = id => props.portfolios.find(book => book.id === id)?.automation

const summary = ref(null)
const open = ref(false)
const dialog = ref(null)
const closeButton = ref(null)
let threshold = readThreshold(globalThis.localStorage)
let lastBeat = NaN
let heartbeat
let checking = false
let restoreFocus = null
const presenceLeaseKey = `bullward-presence-poller:${props.profile}`
const presenceOwner = globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36)

const exits = computed(() => exitItems(summary.value?.exits))
const exitCount = computed(() => exitTotal(summary.value?.exits))
const realized = computed(() => summary.value?.pnl?.realized_total ?? '0')
const books = computed(() => summary.value?.pnl?.by_book ?? [])
const runs = computed(() => summary.value?.runs ?? [])
const counts = computed(() => automationCounts(props.portfolios))
const since = computed(() => summary.value?.since ? new Date(summary.value.since).toLocaleString() : '')

async function beat() {
  if (open.value || document.hidden || !claimLease(globalThis.localStorage, presenceLeaseKey, presenceOwner,
    Date.now(), HEARTBEAT_MS * 2)) return
  try {
    await postJson(presenceUrl(props.profile), {})
    lastBeat = Date.now()
  } catch { /* the next heartbeat retries */ }
}

async function check() {
  if (checking || open.value) return
  checking = true
  try {
    const next = await requestJson(welcomeUrl(props.profile, threshold))
    if (next.away && !document.hidden) {
      summary.value = next
      show()
      return
    }
  } catch { /* the window is optional; presence keeps working */ }
  finally { checking = false }
  await beat()
}

async function show() {
  restoreFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  open.value = true
  await nextTick()
  closeButton.value?.focus()
}

async function dismiss() {
  if (!open.value) return
  open.value = false
  try { await postJson(presenceUrl(props.profile, true), {}) } catch { /* shown again next load */ }
  const target = restoreFocus
  restoreFocus = null
  if (target?.isConnected) target.focus()
  await beat()
}

function onKeydown(event) {
  if (event.key === 'Escape') {
    event.preventDefault()
    dismiss()
    return
  }
  if (event.key !== 'Tab' || !dialog.value) return
  const items = [...dialog.value.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
    .filter(item => !item.disabled)
  if (!items.length) return
  const first = items[0]
  const last = items[items.length - 1]
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
}

function onVisibility() {
  if (document.hidden) return
  if (dueForCheck(lastBeat, Date.now(), threshold)) check()
  else beat()
}

function onThreshold() {
  threshold = readThreshold(globalThis.localStorage)
}

function onStorage(event) {
  if (event.key === THRESHOLD_KEY) onThreshold()
}

onMounted(() => {
  check()
  heartbeat = setInterval(beat, HEARTBEAT_MS)
  document.addEventListener('visibilitychange', onVisibility)
  window.addEventListener('pagehide', onPageHide)
  window.addEventListener(THRESHOLD_EVENT, onThreshold)
  window.addEventListener('storage', onStorage)
})
function onPageHide() { releaseLease(globalThis.localStorage, presenceLeaseKey, presenceOwner) }
onBeforeUnmount(() => {
  clearInterval(heartbeat)
  document.removeEventListener('visibilitychange', onVisibility)
  window.removeEventListener('pagehide', onPageHide)
  window.removeEventListener(THRESHOLD_EVENT, onThreshold)
  window.removeEventListener('storage', onStorage)
  onPageHide()
})
</script>

<template>
  <div v-if="open && summary" class="welcome-backdrop" @click.self="dismiss">
    <section ref="dialog" class="welcome-dialog" role="dialog" aria-modal="true" aria-labelledby="welcome-back-title"
             aria-describedby="welcome-back-intro" data-testid="welcome-back" @keydown="onKeydown">
      <header class="welcome-head">
        <div>
          <p class="eyebrow">WHILE YOU WERE AWAY</p>
          <h2 id="welcome-back-title">Welcome back</h2>
          <p id="welcome-back-intro" class="welcome-intro">
            Away {{ formatAway(summary.away_minutes) }}<template v-if="since"> · since {{ since }}</template>.
            Paper automation kept running on the server.
          </p>
        </div>
        <button ref="closeButton" type="button" class="welcome-close" aria-label="Dismiss welcome back summary" @click="dismiss">✕</button>
      </header>

      <div v-if="marketDays.notices.length" class="market-notice" data-testid="welcome-market">
        <span v-for="notice in marketDays.notices" :key="notice.day">{{ notice.text }}</span>
      </div>

      <div class="welcome-cards">
        <article class="welcome-card" data-testid="welcome-orders">
          <span class="label">Orders</span>
          <strong>{{ summary.orders.count }}</strong>
          <small>{{ summary.orders.buys }} buys · {{ summary.orders.sells }} sells · {{ summary.orders.filled }} filled</small>
          <small v-if="summary.orders.rejected_or_skipped" class="tone-warn">{{ summary.orders.rejected_or_skipped }} rejected or skipped</small>
        </article>
        <article class="welcome-card" data-testid="welcome-pnl">
          <span class="label">Automated realized P&amp;L</span>
          <strong :class="toneClass(realized)">{{ formatMoney(realized) }}</strong>
          <small v-for="book in books" :key="book.book">
            {{ book.name }} <AutomationBadge :automation="byBook(book.book)" dot-only />: <span :class="toneClass(book.realized)">{{ formatMoney(book.realized) }}</span> · {{ book.orders }} orders
          </small>
        </article>
        <article class="welcome-card" data-testid="welcome-exits">
          <span class="label">Exits</span>
          <strong>{{ exitCount }}</strong>
          <small v-for="item in exits" :key="item.key" :class="'tone-' + item.tone">{{ item.label }}: {{ item.count }}</small>
          <small v-if="!exits.length">No managed exits</small>
        </article>
        <article class="welcome-card" data-testid="welcome-gates">
          <span class="label">Gate rejections</span>
          <strong :class="{ 'tone-warn': summary.gates.rejections }">{{ summary.gates.rejections }}</strong>
          <small v-for="item in summary.gates.top_codes" :key="item.code"><code>{{ item.code }}</code> × {{ item.count }}</small>
          <small v-if="!summary.gates.rejections">No entries blocked</small>
        </article>
        <article class="welcome-card" data-testid="welcome-runs">
          <span class="label">Runs</span>
          <strong>{{ counts.total }} <AutomationBadge :counts="counts" /></strong>
          <small v-for="run in runs" :key="run.run" :class="'tone-' + runTone(run)">{{ run.book_name }}<template v-if="byBook(run.book)?.run_id === run.run"> <AutomationBadge :automation="byBook(run.book)" /></template><template v-else>: {{ runLabel(run) }}</template></small>
          <small v-if="!runs.length">No automation runs</small>
        </article>
      </div>

      <ul v-if="summary.notes.length" class="welcome-notes" aria-label="Summary notes">
        <li v-for="(note, index) in summary.notes" :key="index" :class="'welcome-note ' + severityClass(note.severity)">
          <b>{{ SEVERITY_LABELS[severityClass(note.severity)] }}</b> {{ note.text }}
        </li>
      </ul>

      <footer class="welcome-actions">
        <small>Shown after {{ summary.threshold_minutes }} minutes away. Change this in Automation · Advanced settings.</small>
        <button type="button" class="primary-action" @click="dismiss">Got it</button>
      </footer>
    </section>
  </div>
</template>
