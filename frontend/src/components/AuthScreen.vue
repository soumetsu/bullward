<script setup>
// Full-screen local account screen: sign in, create an account, or set a password on an existing local profile.
import { computed, nextTick, onMounted, ref, useId, watch } from 'vue'
import {
  authErrorField, broadcastAuthChange, normalizeLogin, passwordStrength, signIn, signUp, validateSignIn, validateSignUp,
} from '../accounts.js'
import { IS_LIVE } from '../environment'
import { routeHref } from '../routes'

const props = defineProps({
  mode: { type: String, default: 'signin' }, // signin | signup | claim
  // Protected profile this screen is unlocking (sign-in) or the passwordless profile being claimed.
  target: { type: Object, default: null },
  localProfiles: { type: Array, default: () => [] },
  account: { type: Object, default: null },
  // The profile the workstation currently has open; a passwordless one needs no sign-in.
  currentProfile: { type: Object, default: null },
  dark: Boolean,
})
const emit = defineEmits(['authenticated', 'mode', 'use-profile', 'cancel', 'toggle-dark', 'open-demo'])
const uid = useId()
const id = name => `auth-${name}-${uid}`

const displayName = ref('')
const login = ref('')
const password = ref('')
const confirm = ref('')
const showPassword = ref(false)
const errors = ref({})
const formError = ref('')
const busy = ref(false)
const submitted = ref(false)

const creating = computed(() => props.mode !== 'signin')
const passwordlessCurrent = computed(() => props.mode === 'signin' && !props.target
  && props.currentProfile && !props.currentProfile.has_credentials ? props.currentProfile : null)
const claimHref = routeHref('signup') + '&claim=1'
const strength = computed(() => passwordStrength(password.value))
const title = computed(() => props.mode === 'claim'
  ? 'Set a password'
  : props.mode === 'signup' ? 'Create your account' : props.target ? `Sign in to ${props.target.name}` : 'Sign in')
const subtitle = computed(() => props.mode === 'claim'
  ? `Protect the local profile “${props.target?.name}”. Its portfolios, watchlists and history stay as they are.`
  : props.mode === 'signup'
    ? 'One account holds all of your paper portfolios, watchlists and preferences on this workstation.'
    : props.target ? 'This account is password protected. Sign in to view and trade its portfolios.' : 'Use the username or email you registered on this workstation.')

function reset() {
  displayName.value = props.mode === 'claim' ? props.target?.name ?? '' : ''
  password.value = ''
  confirm.value = ''
  errors.value = {}
  formError.value = ''
  submitted.value = false
  showPassword.value = false
}
async function focusFirst() {
  await nextTick()
  document.querySelector('.auth-form input')?.focus({ preventScroll: true })
}
// AC7-1: watch the two values, not a fresh array of them. A workspace refresh (every 5 s on polled views) hands in a
// new target object with the same id; an array getter changed on each one and wiped the password being typed.
watch([() => props.mode, () => props.target?.id], () => { reset(); focusFirst() }, { immediate: true })
onMounted(focusFirst)

function validate() {
  errors.value = creating.value
    ? validateSignUp({ displayName: displayName.value, login: login.value, password: password.value, confirm: confirm.value })
    : validateSignIn({ login: login.value, password: password.value })
  return !Object.keys(errors.value).length
}
watch([displayName, login, password, confirm], () => { if (submitted.value) validate() })

async function submit() {
  if (busy.value) return
  submitted.value = true
  formError.value = ''
  if (!validate()) {
    await nextTick()
    document.querySelector('.auth-card [aria-invalid="true"]')?.focus()
    return
  }
  busy.value = true
  try {
    const result = creating.value
      ? await signUp({ display_name: displayName.value.trim(), login: normalizeLogin(login.value), password: password.value,
        ...(props.mode === 'claim' && props.target ? { profile_id: props.target.id } : {}) })
      : await signIn({ login: normalizeLogin(login.value), password: password.value })
    password.value = ''
    confirm.value = ''
    broadcastAuthChange()
    emit('authenticated', { ...result, created: creating.value })
  } catch (cause) {
    const field = authErrorField(cause)
    if (field === 'form') formError.value = cause.message
    else errors.value = { ...errors.value, [field]: cause.message }
    password.value = creating.value ? password.value : ''
  } finally {
    busy.value = false
  }
}
const described = (name, extra = '') => [errors.value[name] ? id(name + '-error') : '', extra].filter(Boolean).join(' ') || undefined
</script>

<template>
  <div class="auth-shell" :data-mode="mode">
    <aside class="auth-brand" aria-hidden="true">
      <div class="auth-brand-top"><span class="brand-mark">I↗</span><strong>BULLWARD</strong><span class="auth-tag">WORKSTATION</span></div>
      <dl class="auth-facts">
        <div><dt>STORAGE</dt><dd>Local SQLite on this machine</dd></div>
        <div><dt>PASSWORD</dt><dd>scrypt hash · per-account salt</dd></div>
        <div><dt>SESSION</dt><dd>HttpOnly cookie · 14 days · revoked on sign-out</dd></div>
        <div><dt>EXECUTION</dt><dd>Paper and sandbox only</dd></div>
      </dl>
      <p class="auth-brand-foot">Local accounts. Not a hosted login: no email, no password reset yet.</p>
    </aside>

    <main class="auth-main">
      <div class="auth-topbar">
        <a class="auth-back" href="/" @click.prevent="emit('cancel')">← Workstation</a>
        <button type="button" class="auth-theme" :aria-label="dark ? 'Light mode' : 'Dark mode'" @click="emit('toggle-dark')">{{ dark ? 'Light' : 'Dark' }}</button>
      </div>
      <section class="auth-card" :aria-labelledby="id('title')">
        <p class="auth-eyebrow">{{ mode === 'signin' ? 'ACCOUNT · SIGN IN' : mode === 'claim' ? 'ACCOUNT · SECURE PROFILE' : 'ACCOUNT · SIGN UP' }}</p>
        <h1 :id="id('title')">{{ title }}</h1>
        <p class="auth-sub">{{ subtitle }}</p>

        <div v-if="mode !== 'claim'" class="auth-tabs" role="tablist" aria-label="Account action">
          <button type="button" role="tab" :aria-selected="mode === 'signin'" @click="emit('mode', 'signin')">Sign in</button>
          <button type="button" role="tab" :aria-selected="mode === 'signup'" @click="emit('mode', 'signup')">Create account</button>
        </div>

        <div v-if="passwordlessCurrent" class="auth-local-note" role="note">
          <p><strong>“{{ passwordlessCurrent.name }}” has no username or password.</strong> It is a local profile that opens
            without signing in. Sign in here only with an account you created.</p>
          <p class="auth-local-actions">
            <button type="button" @click="emit('cancel')">Back to workstation</button>
            <a :href="claimHref">Set a password for {{ passwordlessCurrent.name }}</a>
          </p>
        </div>

        <p v-if="formError" class="auth-alert" role="alert">{{ formError }}</p>

        <form class="auth-form" novalidate @submit.prevent="submit">
          <div v-if="creating" class="auth-field">
            <label :for="id('name')">Display name</label>
            <input :id="id('name')" v-model="displayName" maxlength="48" autocomplete="nickname"
                   :aria-invalid="!!errors.displayName" :aria-describedby="described('displayName')" :disabled="busy">
            <p v-if="errors.displayName" :id="id('displayName-error')" class="auth-error">{{ errors.displayName }}</p>
          </div>
          <div class="auth-field">
            <label :for="id('login')">Username or email</label>
            <input :id="id('login')" v-model="login" maxlength="128" autocapitalize="none"
                   spellcheck="false" autocomplete="username"
                   :aria-invalid="!!errors.login" :aria-describedby="described('login', creating ? id('login-help') : '')" :disabled="busy">
            <p v-if="creating && !errors.login" :id="id('login-help')" class="auth-help">Case-insensitive. Stored only on this machine.</p>
            <p v-if="errors.login" :id="id('login-error')" class="auth-error">{{ errors.login }}</p>
          </div>
          <div class="auth-field">
            <label :for="id('password')">Password</label>
            <div class="auth-secret">
              <input :id="id('password')" v-model="password" :type="showPassword ? 'text' : 'password'" maxlength="256"
                     :autocomplete="creating ? 'new-password' : 'current-password'"
                     :aria-invalid="!!errors.password" :aria-describedby="described('password', creating ? id('strength') : '')" :disabled="busy">
              <button type="button" class="auth-reveal" :aria-pressed="showPassword" :aria-controls="id('password')"
                      @click="showPassword = !showPassword">{{ showPassword ? 'Hide' : 'Show' }}</button>
            </div>
            <div v-if="creating" :id="id('strength')" class="auth-strength" :data-score="strength.score" aria-live="polite">
              <span class="auth-meter" aria-hidden="true"><i v-for="n in 4" :key="n" :class="{ on: strength.score >= n }"></i></span>
              <span class="auth-strength-label">{{ password ? strength.label : 'Strength' }}</span>
              <small v-if="password && strength.hints.length && !errors.password">Needs {{ strength.hints.join(' · ') }}</small>
              <small v-else-if="!password">10+ characters with three of: lowercase, uppercase, number, symbol</small>
            </div>
            <p v-if="errors.password" :id="id('password-error')" class="auth-error">{{ errors.password }}</p>
          </div>
          <div v-if="creating" class="auth-field">
            <label :for="id('confirm')">Confirm password</label>
            <input :id="id('confirm')" v-model="confirm" :type="showPassword ? 'text' : 'password'" maxlength="256" autocomplete="new-password"
                   :aria-invalid="!!errors.confirm" :aria-describedby="described('confirm')" :disabled="busy">
            <p v-if="errors.confirm" :id="id('confirm-error')" class="auth-error">{{ errors.confirm }}</p>
          </div>
          <button class="auth-submit" type="submit" :disabled="busy">
            {{ busy ? 'Working…' : mode === 'signin' ? 'Sign in' : mode === 'claim' ? 'Set password and sign in' : 'Create account' }}
          </button>
          <p v-if="mode === 'signin'" class="auth-help">Forgot your password? Reset is not available yet on local accounts.</p>
        </form>

        <button v-if="!IS_LIVE && (mode === 'signin' || mode === 'signup')" type="button" class="auth-demo"
                :disabled="busy" @click="emit('open-demo')">Enter Demo mode</button>

        <div v-if="localProfiles.length || account" class="auth-alt">
          <p class="auth-eyebrow">OR CONTINUE WITH</p>
          <ul>
            <li v-if="account && account.id !== target?.id">
              <button type="button" @click="emit('use-profile', account.id)">
                <span class="auth-avatar" aria-hidden="true">{{ account.avatar || '👤' }}</span>
                <span><strong>{{ account.name }}</strong><small>Signed in · {{ account.login }}</small></span>
              </button>
            </li>
            <li v-for="item in localProfiles" :key="item.id">
              <button type="button" @click="emit('use-profile', item.id)">
                <span class="auth-avatar" aria-hidden="true">{{ item.avatar || '👤' }}</span>
                <span><strong>{{ item.name }}</strong><small>Local profile · no password</small></span>
              </button>
            </li>
          </ul>
        </div>
      </section>
    </main>
  </div>
</template>

<style>
body:has(.auth-shell) .app-header, body:has(.auth-shell) .chat-launch { display: none !important; }
.auth-shell {
  position: fixed; inset: 0; z-index: 500; display: grid; grid-template-columns: minmax(280px, 38%) minmax(0, 1fr); overflow: auto;
  background: var(--term-bg); color: var(--term-text); font-variant-numeric: tabular-nums;
}
.auth-brand {
  display: flex; flex-direction: column; justify-content: space-between; gap: 28px; padding: 36px 40px;
  background: #0b1220; color: #cbd5e1; border-right: 1px solid #1e293b;
  background-image: linear-gradient(#ffffff08 1px, transparent 1px), linear-gradient(90deg, #ffffff08 1px, transparent 1px);
  background-size: 28px 28px;
}
.auth-brand-top { display: flex; align-items: center; gap: 10px; color: #f8fafc; letter-spacing: .14em; }
.auth-brand .brand-mark { display: inline-grid; place-items: center; width: 34px; height: 34px; border: 1px solid #334155; border-radius: 3px; font-weight: 800; letter-spacing: 0; }
.auth-tag { padding: 2px 6px; border: 1px solid #334155; border-radius: 2px; font: 700 10px/1.4 var(--term-mono); color: #94a3b8; }
.auth-facts { display: grid; gap: 14px; margin: 0; font-family: var(--term-mono); }
.auth-facts div { display: grid; gap: 3px; padding-left: 12px; border-left: 2px solid #1d4ed8; }
.auth-facts dt { font-size: 10px; letter-spacing: .12em; color: #64748b; }
.auth-facts dd { margin: 0; font-size: 13px; color: #e2e8f0; }
.auth-brand-foot { margin: 0; font-size: 12px; color: #64748b; }
.auth-main { display: flex; flex-direction: column; align-items: center; padding: 18px 24px 40px; min-width: 0; }
.auth-topbar { display: flex; justify-content: space-between; align-items: center; width: min(460px, 100%); margin-bottom: 8vh; }
.auth-back { color: var(--term-text-muted); text-decoration: none; font-size: 13px; }
.auth-back:hover { color: var(--term-accent); }
.auth-theme { padding: 4px 10px; font-size: 12px; border: 1px solid var(--term-border); border-radius: var(--term-radius); background: var(--term-surface); color: var(--term-text); }
.auth-card { width: min(460px, 100%); padding: 28px 30px; background: var(--term-surface); border: 1px solid var(--term-border); border-top: 3px solid var(--term-accent); border-radius: var(--term-radius); box-shadow: 0 1px 2px #0000000d; }
.auth-eyebrow { margin: 0 0 8px; font: 700 10.5px/1.3 var(--term-mono); letter-spacing: .12em; color: var(--term-text-muted); }
.auth-card h1 { margin: 0 0 6px; font-size: 24px; letter-spacing: -.01em; }
.auth-sub { margin: 0 0 18px; color: var(--term-text-muted); font-size: 13.5px; line-height: 1.45; }
.auth-tabs { display: grid; grid-template-columns: 1fr 1fr; margin-bottom: 18px; border: 1px solid var(--term-border); border-radius: var(--term-radius); overflow: hidden; }
.auth-tabs button { padding: 9px; border: 0; border-radius: 0; background: var(--term-surface-alt); color: var(--term-text-muted); font-weight: 600; font-size: 13px; cursor: pointer; }
.auth-tabs button + button { border-left: 1px solid var(--term-border); }
.auth-tabs button[aria-selected="true"] { background: var(--term-surface); color: var(--term-text); box-shadow: inset 0 -2px 0 var(--term-accent); }
.auth-form { display: grid; gap: 14px; }
.auth-field { display: grid; gap: 5px; }
.auth-field label { font-size: 12px; font-weight: 650; color: var(--term-text); }
.auth-field input { box-sizing: border-box; width: 100%; height: 38px; padding: 0 10px; border: 1px solid var(--term-border-strong); border-radius: var(--term-radius); background: var(--term-surface); color: var(--term-text); font-size: 14px; }
.auth-field input:focus { outline: 2px solid var(--term-accent); outline-offset: 0; border-color: var(--term-accent); }
.auth-field input[aria-invalid="true"] { border-color: var(--term-neg); }
.auth-secret { display: flex; }
.auth-secret input { border-top-right-radius: 0; border-bottom-right-radius: 0; font-family: var(--term-mono); }
.auth-reveal { flex: none; width: 64px; border: 1px solid var(--term-border-strong); border-left: 0; border-radius: 0 var(--term-radius) var(--term-radius) 0; background: var(--term-surface-alt); color: var(--term-text); font-size: 12px; font-weight: 600; cursor: pointer; }
.auth-strength { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; font-size: 12px; color: var(--term-text-muted); }
.auth-strength small { flex-basis: 100%; }
.auth-meter { display: inline-grid; grid-template-columns: repeat(4, 28px); gap: 3px; }
.auth-meter i { height: 4px; background: var(--term-border); }
.auth-strength[data-score="1"] .auth-meter i.on { background: var(--term-neg); }
.auth-strength[data-score="2"] .auth-meter i.on { background: var(--term-warn); }
.auth-strength[data-score="3"] .auth-meter i.on, .auth-strength[data-score="4"] .auth-meter i.on { background: var(--term-pos); }
.auth-strength-label { font-family: var(--term-mono); font-weight: 700; color: var(--term-text); }
.auth-help { margin: 0; font-size: 12px; color: var(--term-text-dim); }
.auth-local-note { margin: 0 0 14px; padding: 10px 12px; border: 1px solid var(--term-border, #cbd5e1); border-left: 3px solid #2563eb; font-size: 13px; line-height: 1.45; }
.auth-local-note p { margin: 0; }
.auth-local-actions { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; margin-top: 8px !important; }
.auth-local-actions button { font: inherit; font-weight: 600; padding: 4px 10px; cursor: pointer; }
.auth-local-actions a { font-weight: 600; }
.auth-error { margin: 0; font-size: 12.5px; color: var(--term-neg); font-weight: 600; }
.auth-alert { margin: 0 0 14px; padding: 9px 12px; border: 1px solid var(--term-neg); border-left-width: 3px; border-radius: var(--term-radius); background: var(--term-sell-soft); color: var(--term-neg); font-size: 13px; font-weight: 600; }
.auth-submit { height: 40px; border: 1px solid var(--term-accent); border-radius: var(--term-radius); background: var(--term-accent); color: #fff; font-weight: 700; font-size: 14px; cursor: pointer; }
.auth-submit:hover:not(:disabled) { background: var(--term-accent-hover); }
.auth-submit:disabled { opacity: .7; cursor: progress; }
.auth-card .auth-demo { width: 100%; margin-top: 16px; color: #513600; background: #ffdfa4; border-color: #e1b967; }
.auth-card .auth-demo:hover:enabled { background: #ffe9be; }
.auth-alt { margin-top: 22px; padding-top: 16px; border-top: 1px solid var(--term-border); }
.auth-alt ul { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
.auth-alt button { display: flex; align-items: center; gap: 10px; width: 100%; padding: 8px 10px; border: 1px solid var(--term-border); border-radius: var(--term-radius); background: var(--term-surface-alt); color: var(--term-text); text-align: left; cursor: pointer; }
.auth-alt button:hover { border-color: var(--term-accent); }
.auth-alt button span:last-child { display: grid; gap: 2px; }
.auth-alt small { color: var(--term-text-muted); font-size: 11.5px; }
.auth-avatar { display: grid; place-items: center; width: 30px; height: 30px; border: 1px solid var(--term-border); border-radius: 3px; font-size: 16px; }
@media (max-width: 820px) {
  .auth-shell { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto 1fr; }
  .auth-brand { padding: 16px 20px; gap: 12px; min-width: 0; }
  .auth-facts, .auth-brand-foot { display: none; }
  .auth-topbar { margin-bottom: 18px; }
  .auth-card { padding: 22px 18px; }
}
[data-theme=dark] .auth-brand { background-color: #050505; border-color: #1f1f1f; }
/* Restate account-screen colors over the global dark theme, which recolors controls and text at id specificity. */
[data-theme=dark] #app :is(.auth-card, .auth-shell) { color: var(--term-text); }
[data-theme=dark] #app .auth-card { background: var(--term-surface); border-color: var(--term-border); border-top-color: var(--term-accent); }
[data-theme=dark] #app .auth-field input, [data-theme=dark] #app .onb-card textarea { background: var(--term-surface-alt); border-color: var(--term-border-strong); color: var(--term-text); }
[data-theme=dark] #app .auth-field input[aria-invalid="true"] { border-color: var(--term-neg); }
[data-theme=dark] #app :is(.auth-submit, .onb-actions .auth-submit) { background: var(--term-accent); border-color: var(--term-accent); color: #fff; }
[data-theme=dark] #app :is(.auth-reveal, .auth-theme, .onb-actions button:not(.auth-submit)) { background: var(--term-surface-alt); border-color: var(--term-border-strong); color: var(--term-text); }
[data-theme=dark] #app .auth-tabs button { background: var(--term-surface-alt); color: var(--term-text-muted); border-color: var(--term-border); }
[data-theme=dark] #app .auth-tabs button[aria-selected="true"] { background: var(--term-surface); color: var(--term-text); }
[data-theme=dark] #app .auth-alt button { background: var(--term-surface-alt); border-color: var(--term-border); color: var(--term-text); }
[data-theme=dark] #app :is(.auth-error, .auth-alert) { color: var(--term-neg); }
[data-theme=dark] #app .auth-alert { background: var(--term-sell-soft); }
[data-theme=dark] #app :is(.auth-sub, .auth-eyebrow, .auth-help, .auth-alt small, .auth-strength small, .onb-tile small, .auth-back) { color: var(--term-text-muted); }
[data-theme=dark] #app .auth-strength-label { color: var(--term-text); }
[data-theme=dark] #app .auth-facts dd, [data-theme=dark] #app .auth-brand-top strong { color: #e2e8f0; }
[data-theme=dark] #app :is(.auth-facts dt, .auth-brand-foot, .onb-step-no) { color: #737373; }
[data-theme=dark] #app .onb-steps button { background: transparent; color: #a3a3a3; }
[data-theme=dark] #app .onb-steps button[aria-current="step"] { background: #ffffff10; color: #fafafa; }
[data-theme=dark] #app .onb-tile { background: var(--term-surface-alt); border-color: var(--term-border); }
[data-theme=dark] #app .onb-tile:has(input:checked) { background: var(--term-accent-soft); border-color: var(--term-accent); }
[data-theme=dark] #app .onb-segment span { background: var(--term-surface-alt); border-color: var(--term-border-strong); color: var(--term-text-muted); }
[data-theme=dark] #app .onb-segment input:checked + span { background: var(--term-accent); border-color: var(--term-accent); color: #fff; }
[data-theme=dark] #app .onb-skip { background: transparent; border-color: transparent; color: var(--term-text-muted); }
[data-theme=dark] #app .onb-review, [data-theme=dark] #app .onb-review div { border-color: var(--term-border); }
</style>
