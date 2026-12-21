<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { DEFAULT_SYMBOL, routeHref } from '../routes'
import { summarizeEngineTelemetry } from '../engineTelemetry'

const props = defineProps({
  telemetry: { type: Object, required: true },
  now: { type: Number, required: true },
  automationRunningLocally: { type: Boolean, default: false },
  workspaceFresh: { type: Boolean, default: false },
  workspaceCheckedAtMs: { type: Number, default: null },
  workspaceError: { type: String, default: '' },
  selectedPortfolioName: { type: String, default: '' },
  selectedPortfolioAutomation: Object,
  selectedPortfolioAutomatedSymbols: { type: Array, default: null },
})
const emit = defineEmits(['refresh'])

const open = ref(false)
const root = ref(null)
const trigger = ref(null)
const technicalHref = routeHref('technical')

const summary = computed(() => summarizeEngineTelemetry(props.telemetry, {
  nowMs: props.now,
  automationRunningLocally: props.automationRunningLocally,
  workspaceFresh: props.workspaceFresh,
  workspaceCheckedAtMs: props.workspaceCheckedAtMs,
  workspaceError: props.workspaceError,
  selectedPortfolioName: props.selectedPortfolioName,
  selectedPortfolioAutomation: props.selectedPortfolioAutomation,
  selectedPortfolioAutomatedSymbols: props.selectedPortfolioAutomatedSymbols,
}))

const toggleAriaLabel = computed(() =>
  `Server status: ${summary.value.serverLabel}, ${summary.value.feedLabel}`)

function close(restoreFocus = false) {
  if (!open.value) return
  open.value = false
  if (restoreFocus) trigger.value?.focus()
}

function toggle() {
  open.value = !open.value
}

function onDocumentClick(event) {
  if (!open.value) return
  if (root.value && !root.value.contains(event.target)) close(false)
}

function onDocumentKeydown(event) {
  if (open.value && event.key === 'Escape') {
    event.preventDefault()
    close(true)
  }
}

onMounted(() => {
  document.addEventListener('click', onDocumentClick)
  document.addEventListener('keydown', onDocumentKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('click', onDocumentClick)
  document.removeEventListener('keydown', onDocumentKeydown)
})
</script>

<template>
  <div ref="root" class="engine-status" :data-tone="summary.tone">
    <button
      ref="trigger"
      type="button"
      class="engine-status-toggle"
      :aria-expanded="open"
      aria-controls="engine-status-panel"
      :aria-label="toggleAriaLabel"
      :title="summary.serverLabel + ' · ' + summary.feedLabel + ' · ' + summary.freshness"
      @click="toggle"
    >
      <span class="engine-status-dot" :class="summary.tone" aria-hidden="true"></span>
      <span class="engine-status-label">{{ summary.badge }}</span>
    </button>
    <span class="sr-only" aria-live="polite" aria-atomic="true">{{ summary.announcement }}</span>
    <section
      v-if="open"
      id="engine-status-panel"
      class="engine-status-panel"
      role="region"
      aria-label="Server and feed status"
    >
      <div class="engine-status-head">
        <strong>Server &amp; feed</strong>
        <span class="engine-status-freshness">{{ summary.freshness }}</span>
      </div>
      <dl class="engine-status-list">
        <div>
          <dt>Backend API</dt>
          <dd>{{ summary.serverLabel }}</dd>
        </div>
        <div>
          <dt>Market feed</dt>
          <dd>
            <span>{{ summary.feedLabel }}</span>
            <small v-if="summary.savedMinutes !== null">{{ summary.savedMinutes.toLocaleString('en-US') }} saved {{ DEFAULT_SYMBOL }} minutes</small>
          </dd>
        </div>
        <div>
          <dt>Paper automation</dt>
          <dd>
            <span>{{ summary.automation.label }}</span>
            <small>{{ summary.automation.detail }}</small>
          </dd>
        </div>
      </dl>
      <p class="engine-status-note">{{ summary.detail }}</p>
      <div class="engine-status-actions">
        <button type="button" class="quiet" :disabled="summary.checking" @click="emit('refresh')">
          {{ summary.checking ? 'Checking…' : 'Refresh status' }}
        </button>
        <a :href="technicalHref" @click="close(false)">Technical diagnostics</a>
      </div>
    </section>
  </div>
</template>
