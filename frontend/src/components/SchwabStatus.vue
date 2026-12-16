<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  authorizeSchwab,
  fetchSchwabStatus,
  summarizeSchwabStatus,
  unavailableSchwabStatus,
} from '../schwabStatus'

const props = defineProps({
  mode: { type: String, default: 'panel' }, // 'panel' (Technical) | 'compact' (Dashboard / Automation)
})

const loading = ref(true)
const checking = ref(false)
const submitting = ref(false)
const expanded = ref(false)
const status = ref(unavailableSchwabStatus())
const redirectUrl = ref('')
const feedback = ref('')
const error = ref('')

const summary = computed(() => summarizeSchwabStatus(status.value))
const showAuthControls = computed(() =>
  status.value.available && (
    status.value.configured ||
    Boolean(status.value.authUrl) ||
    ['needs_login', 'expiring', 'expired'].includes(status.value.state)
  ),
)

const eastern = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York',
  month: 'short',
  day: 'numeric',
  year: 'numeric',
  hour: 'numeric',
  minute: '2-digit',
  timeZoneName: 'short',
})
const formatTime = value => value ? eastern.format(new Date(value)) : 'Unavailable'

let pending = null

async function refresh() {
  pending?.abort()
  const controller = new AbortController()
  pending = controller
  checking.value = true
  try {
    const next = await fetchSchwabStatus(globalThis.fetch, { signal: controller.signal })
    if (!controller.signal.aborted) {
      status.value = next
    }
  } catch (cause) {
    if (cause?.name !== 'AbortError') {
      status.value = unavailableSchwabStatus()
    }
  } finally {
    if (pending === controller) pending = null
    checking.value = false
    loading.value = false
  }
}

async function authorize() {
  if (submitting.value) return
  submitting.value = true
  error.value = ''
  feedback.value = ''
  try {
    const result = await authorizeSchwab(redirectUrl.value)
    if (!result.ok) {
      error.value = result.error
      if (result.status) status.value = result.status
      return
    }
    status.value = result.status
    redirectUrl.value = ''
    feedback.value = 'Schwab authorization updated.'
    if (props.mode === 'compact' && result.status.state === 'ok') {
      expanded.value = false
    }
  } finally {
    submitting.value = false
  }
}

onMounted(() => { refresh() })
onBeforeUnmount(() => { pending?.abort() })
</script>

<template>
  <section v-if="mode === 'panel'" class="panel schwab-panel" data-testid="schwab-panel" aria-labelledby="schwab-heading">
    <div class="schwab-head">
      <div>
        <h2 id="schwab-heading">Charles Schwab Trader API</h2>
        <span class="schwab-chip" :class="summary.tone" data-testid="schwab-status-chip">{{ summary.badge }}</span>
      </div>
      <button type="button" class="quiet" :disabled="checking || submitting" @click="refresh">
        {{ checking ? 'Checking…' : 'Refresh status' }}
      </button>
    </div>
    <p class="schwab-detail">{{ loading ? 'Checking Schwab status…' : summary.detail }}</p>
    <dl v-if="status.available" class="schwab-meta">
      <div><dt>OAuth state</dt><dd>{{ summary.label }}</dd></div>
      <div>
        <dt>Refresh token (7-day)</dt>
        <dd>
          {{ summary.daysText || (status.authorized ? 'Active' : 'Not authorized') }}
          <small v-if="status.refreshExpiresAt">Expires {{ formatTime(status.refreshExpiresAt) }}</small>
        </dd>
      </div>
      <div>
        <dt>Access token (30-min)</dt>
        <dd>{{ status.accessExpiresAt ? 'Expires ' + formatTime(status.accessExpiresAt) : 'Not active' }}</dd>
      </div>
      <div><dt>Order routing</dt><dd>{{ summary.liveLabel }}</dd></div>
    </dl>
    <div v-if="showAuthControls" class="schwab-auth">
      <div class="schwab-actions">
        <a v-if="status.authUrl" :href="status.authUrl" target="_blank" rel="noopener noreferrer"
           class="schwab-connect" data-testid="schwab-connect-link">Connect Schwab ↗</a>
        <small v-if="status.authUrl">Sign in at Schwab, approve access, then copy the full redirect URL from your browser address bar and paste it below.</small>
        <small v-else>Complete login with your configured Schwab callback URL and paste the full redirect URL below.</small>
      </div>
      <form class="schwab-form" @submit.prevent="authorize">
        <label>
          <span>Redirect URL</span>
          <input v-model="redirectUrl" type="url" autocomplete="off" spellcheck="false"
                 placeholder="https://127.0.0.1:8182/?code=..."
                 :disabled="submitting" data-testid="schwab-redirect-input">
        </label>
        <button type="submit" class="primary-action" :disabled="submitting || !redirectUrl.trim()"
                data-testid="schwab-authorize-btn">
          {{ submitting ? 'Authorizing…' : 'Authorize Schwab' }}
        </button>
      </form>
      <p v-if="feedback" class="schwab-feedback positive-change">{{ feedback }}</p>
      <p v-if="error" class="schwab-error negative-change" role="alert">{{ error }}</p>
    </div>
  </section>

  <div v-else-if="!loading && status.available" class="schwab-compact" :class="summary.tone" data-testid="schwab-banner">
    <div class="schwab-compact-row">
      <span class="schwab-chip" :class="summary.tone" data-testid="schwab-status-chip">{{ summary.badge }}</span>
      <span class="schwab-compact-text">{{ summary.detail }}</span>
      <div class="schwab-compact-actions">
        <a v-if="status.authUrl && summary.needsAction" :href="status.authUrl" target="_blank" rel="noopener noreferrer"
           class="schwab-connect" data-testid="schwab-connect-link">Connect Schwab ↗</a>
        <button v-if="showAuthControls" type="button" class="quiet" :aria-expanded="expanded" @click="expanded = !expanded">
          {{ expanded ? 'Hide login' : (summary.needsAction ? 'Paste redirect URL' : 'Manage Schwab') }}
        </button>
      </div>
    </div>
    <div v-if="expanded && showAuthControls" class="schwab-auth">
      <div v-if="status.authUrl && !summary.needsAction" class="schwab-actions">
        <a :href="status.authUrl" target="_blank" rel="noopener noreferrer"
           class="schwab-connect" data-testid="schwab-connect-link">Connect Schwab ↗</a>
        <small>Open Schwab login and paste the final redirect URL below to renew.</small>
      </div>
      <form class="schwab-form" @submit.prevent="authorize">
        <label>
          <span>Redirect URL</span>
          <input v-model="redirectUrl" type="url" autocomplete="off" spellcheck="false"
                 placeholder="https://127.0.0.1:8182/?code=..."
                 :disabled="submitting" data-testid="schwab-redirect-input">
        </label>
        <button type="submit" class="primary-action" :disabled="submitting || !redirectUrl.trim()"
                data-testid="schwab-authorize-btn">
          {{ submitting ? 'Authorizing…' : 'Authorize Schwab' }}
        </button>
      </form>
      <p v-if="feedback" class="schwab-feedback positive-change">{{ feedback }}</p>
      <p v-if="error" class="schwab-error negative-change" role="alert">{{ error }}</p>
    </div>
  </div>
</template>

<style scoped>
.schwab-panel { margin-bottom: 22px; }
.schwab-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
.schwab-head > div { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.schwab-head h2 { margin: 0; font-size: 19px; }
.schwab-detail { margin: 10px 0 0; font-size: 14px; }
.schwab-meta { margin: 12px 0 0; }
.schwab-meta div { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; border-top: 1px solid #e4ebe5; padding-top: 12px; margin-top: 12px; }
.schwab-meta dt { font-size: 14px; text-transform: none; }
.schwab-meta dd { margin: 0; text-align: right; font-size: 14px; }
.schwab-meta dd small { display: block; margin-top: 2px; font-size: 12px; }
.schwab-chip { display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; border: 1px solid #cbd7cf; background: #f4f7f5; color: #354c42; white-space: nowrap; }
.schwab-chip.good { background: #ecfdf3; border-color: #9bd3ad; color: #14532d; }
.schwab-chip.warn { background: #fffbeb; border-color: #f1d08a; color: #78350f; }
.schwab-chip.bad { background: #fef2f2; border-color: #f3b0b0; color: #7f1d1d; }
.schwab-auth { margin-top: 14px; padding-top: 14px; border-top: 1px solid #e4ebe5; display: grid; gap: 12px; }
.schwab-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 14px; }
.schwab-connect { display: inline-flex; align-items: center; padding: 7px 14px; border-radius: 6px; background: #1c5c44; color: #ffffff; text-decoration: none; font-weight: 600; font-size: 13px; }
.schwab-connect:hover { background: #144533; color: #ffffff; }
.schwab-form { display: flex; align-items: flex-end; flex-wrap: wrap; gap: 10px; }
.schwab-form label { flex: 1 1 280px; display: grid; gap: 4px; font-size: 13px; font-weight: 600; }
.schwab-form input { width: 100%; box-sizing: border-box; padding: 8px 10px; border: 1px solid #cad6ce; border-radius: 6px; background: #f8faf7; color: #1f3930; font: inherit; }
.schwab-feedback, .schwab-error { margin: 0; font-size: 13px; font-weight: 600; }
.schwab-compact { margin-bottom: 16px; padding: 10px 14px; border: 1px solid #dfe6df; border-radius: 8px; background: #fafbf9; }
.schwab-compact.warn { border-color: #f1d08a; background: #fffbeb; }
.schwab-compact.bad { border-color: #f3b0b0; background: #fef2f2; }
.schwab-compact-row { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 14px; }
.schwab-compact-text { flex: 1 1 220px; font-size: 13px; color: #465b50; }
.schwab-compact-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-left: auto; }
</style>
