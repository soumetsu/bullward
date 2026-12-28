<script setup>
// Welcome wizard after sign-up (and from Profile settings later). Saves one versioned preferences record per account.
// Answers only set safe defaults (horizon, watchlist seed, dashboard cards); nothing here starts automation or trades.
import { computed, nextTick, ref, useId, watch } from 'vue'
import TickerTextarea from './TickerTextarea.vue'
import {
  AI_OPTIONS, BROKERAGE_OPTIONS, EXPERIENCE_AREAS, EXPERIENCE_LEVELS, GOAL_OPTIONS, HORIZON_OPTIONS,
  INSTRUMENT_OPTIONS, ONBOARDING_STEPS, RISK_OPTIONS, RISK_PERCENT_MAX, RISK_PERCENT_MIN,
  normalizePreferences, parseTickers, preferenceSummary, recommendedInvestingMode, savePreferences, toggleChoice,
} from '../accounts.js'

const props = defineProps({
  profile: { type: Object, required: true },
  preferences: { type: Object, default: null },
  editing: Boolean,
  dark: Boolean,
})
const emit = defineEmits(['saved', 'skip', 'toggle-dark'])
const uid = useId()
// A brand-new account (nothing saved yet) starts from the wizard's suggested defaults.
const initial = value => normalizePreferences(value?.updated_at ? value : null)
const draft = ref(initial(props.preferences))
const tickerText = ref(draft.value.preferred_tickers.join(', '))
const stepIndex = ref(0)
const saving = ref(false)
const error = ref('')
const step = computed(() => ONBOARDING_STEPS[stepIndex.value])
const last = computed(() => stepIndex.value === ONBOARDING_STEPS.length - 1)
const horizonChoices = computed(() => draft.value.horizons.length
  ? HORIZON_OPTIONS.filter(item => draft.value.horizons.includes(item.id)) : HORIZON_OPTIONS)
const linkable = computed(() => draft.value.brokerages.some(id => id === 'webull' || id === 'schwab'))
const summary = computed(() => preferenceSummary({ ...draft.value, preferred_tickers: parseTickers(tickerText.value) }))
const recommendation = computed(() => recommendedInvestingMode({ ...draft.value, preferred_tickers: parseTickers(tickerText.value) }, { includeDraft: true }))

// Reload the draft only for a different saved record. A refreshed copy of the same record, or the unsaved default a
// new account reads, arrives whenever the account or workspace is read again; it must not erase choices made here.
let appliedStamp = props.preferences?.updated_at ?? null
watch(() => props.preferences, value => {
  const stamp = value?.updated_at ?? null
  if (!value || stamp === appliedStamp) return
  appliedStamp = stamp
  draft.value = initial(value)
  tickerText.value = draft.value.preferred_tickers.join(', ')
})
watch(() => draft.value.horizons, horizons => {
  if (horizons.length && !horizons.includes(draft.value.default_horizon)) draft.value.default_horizon = horizons[0]
}, { deep: true })

function toggle(field, id, exclusive = []) { draft.value[field] = toggleChoice(draft.value[field], id, { exclusive }) }
function chooseRisk(option) {
  draft.value.risk_tolerance = option.id
  draft.value.default_risk_percent = option.percent
}
async function go(delta) {
  stepIndex.value = Math.max(0, Math.min(ONBOARDING_STEPS.length - 1, stepIndex.value + delta))
  await nextTick()
  document.getElementById('onb-step-title-' + uid)?.focus({ preventScroll: false })
}
async function jump(index) {
  stepIndex.value = index
  await nextTick()
  document.getElementById('onb-step-title-' + uid)?.focus()
}
async function finish() {
  if (saving.value) return
  saving.value = true
  error.value = ''
  try {
    const saved = await savePreferences(props.profile.id, {
      ...draft.value, preferred_tickers: parseTickers(tickerText.value), completed: true,
    })
    emit('saved', saved)
  } catch (cause) {
    error.value = cause.message
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div class="auth-shell onboarding-shell">
    <aside class="auth-brand onb-rail">
      <div class="auth-brand-top" aria-hidden="true"><span class="brand-mark">I↗</span><strong>BULLWARD</strong><span class="auth-tag">SETUP</span></div>
      <nav aria-label="Setup steps">
        <ol class="onb-steps">
          <li v-for="(item, index) in ONBOARDING_STEPS" :key="item.id">
            <button type="button" :aria-current="index === stepIndex ? 'step' : undefined" :data-done="index < stepIndex"
                    @click="jump(index)">
              <span class="onb-step-no">{{ String(index + 1).padStart(2, '0') }}</span>{{ item.title }}
            </button>
          </li>
        </ol>
      </nav>
      <p class="auth-brand-foot">Saved to {{ profile.name }} on this workstation. Edit any time from Profile &amp; accounts.</p>
    </aside>

    <main class="auth-main">
      <div class="auth-topbar onb-topbar">
        <span class="auth-back">{{ editing ? 'Trading preferences' : 'Welcome, ' + profile.name }}</span>
        <button type="button" class="auth-theme" :aria-label="dark ? 'Light mode' : 'Dark mode'" @click="emit('toggle-dark')">{{ dark ? 'Light' : 'Dark' }}</button>
      </div>
      <section class="auth-card onb-card" :aria-labelledby="'onb-step-title-' + uid" data-testid="onboarding">
        <p class="auth-eyebrow">STEP {{ stepIndex + 1 }} / {{ ONBOARDING_STEPS.length }} · {{ step.title.toUpperCase() }}</p>
        <div class="onb-progress" aria-hidden="true"><i :style="{ width: ((stepIndex + 1) / ONBOARDING_STEPS.length * 100) + '%' }"></i></div>

        <template v-if="step.id === 'goals'">
          <h1 :id="'onb-step-title-' + uid" tabindex="-1">What are you trading for?</h1>
          <fieldset class="onb-group">
            <legend>Goals <small>Choose any</small></legend>
            <label v-for="item in GOAL_OPTIONS" :key="item.id" class="onb-tile">
              <input type="checkbox" :checked="draft.goals.includes(item.id)" @change="toggle('goals', item.id)">
              <span><strong>{{ item.label }}</strong><small>{{ item.help }}</small></span>
            </label>
          </fieldset>
          <fieldset class="onb-group onb-inline">
            <legend>Time horizons <small>Choose any</small></legend>
            <label v-for="item in HORIZON_OPTIONS" :key="item.id" class="onb-tile">
              <input type="checkbox" :checked="draft.horizons.includes(item.id)" @change="toggle('horizons', item.id)">
              <span><strong>{{ item.label }}</strong><small>{{ item.help }}</small></span>
            </label>
          </fieldset>
          <fieldset class="onb-group onb-segment">
            <legend>Default horizon <small>Preselected in Analyzer and automation setup</small></legend>
            <label v-for="item in horizonChoices" :key="item.id">
              <input type="radio" :name="'onb-default-' + uid" :value="item.id" v-model="draft.default_horizon">
              <span>{{ item.label }}</span>
            </label>
          </fieldset>
        </template>

        <template v-else-if="step.id === 'experience'">
          <h1 :id="'onb-step-title-' + uid" tabindex="-1">How much experience do you have?</h1>
          <fieldset v-for="area in EXPERIENCE_AREAS" :key="area.id" class="onb-group onb-segment">
            <legend>{{ area.label }}</legend>
            <label v-for="level in EXPERIENCE_LEVELS" :key="level.id">
              <input type="radio" :name="'onb-exp-' + area.id + uid" :value="level.id" v-model="draft.experience[area.id]">
              <span>{{ level.label }}</span>
            </label>
          </fieldset>
          <p class="auth-help">Used later to tune explanations. It does not unlock or restrict any feature.</p>
        </template>

        <template v-else-if="step.id === 'brokerages'">
          <h1 :id="'onb-step-title-' + uid" tabindex="-1">Do you already use a brokerage?</h1>
          <fieldset class="onb-group">
            <legend>Existing brokerages <small>Choose any</small></legend>
            <label v-for="item in BROKERAGE_OPTIONS" :key="item.id" class="onb-tile">
              <input type="checkbox" :checked="draft.brokerages.includes(item.id)" @change="toggle('brokerages', item.id, ['none'])">
              <span><strong>{{ item.label }}</strong><small>{{ item.help }}</small></span>
            </label>
          </fieldset>
          <fieldset v-if="linkable" class="onb-group onb-segment">
            <legend>Link a brokerage</legend>
            <label><input type="radio" :name="'onb-link-' + uid" value="later" v-model="draft.link_timing"><span>Remind me later</span></label>
            <label><input type="radio" :name="'onb-link-' + uid" value="not_now" v-model="draft.link_timing"><span>Not now</span></label>
          </fieldset>
          <p class="onb-note">No brokerage connection is made from this screen. Link the Webull paper account from Paper portfolios when you are ready. Live brokerage execution stays off.</p>
        </template>

        <template v-else-if="step.id === 'risk'">
          <h1 :id="'onb-step-title-' + uid" tabindex="-1">Risk and instruments</h1>
          <fieldset class="onb-group onb-inline">
            <legend>Risk tolerance</legend>
            <label v-for="item in RISK_OPTIONS" :key="item.id" class="onb-tile">
              <input type="radio" :name="'onb-risk-' + uid" :checked="draft.risk_tolerance === item.id" @change="chooseRisk(item)">
              <span><strong>{{ item.label }} · {{ item.percent }}%</strong><small>{{ item.help }}</small></span>
            </label>
          </fieldset>
          <div class="auth-field onb-number">
            <label :for="'onb-riskpct-' + uid">Default risk per trade (% of equity)</label>
            <input :id="'onb-riskpct-' + uid" v-model.number="draft.default_risk_percent" type="number" :min="RISK_PERCENT_MIN" :max="RISK_PERCENT_MAX" step="0.1">
            <p class="auth-help">Within the engine limits ({{ RISK_PERCENT_MIN }}–{{ RISK_PERCENT_MAX }}%). Shown as a hint in automation; each portfolio keeps its own saved risk level.</p>
          </div>
          <fieldset class="onb-group onb-inline">
            <legend>Instruments of interest</legend>
            <label v-for="item in INSTRUMENT_OPTIONS" :key="item.id" class="onb-tile onb-tile-small">
              <input type="checkbox" :checked="draft.instruments.includes(item.id)" @change="toggle('instruments', item.id)">
              <span><strong>{{ item.label }}</strong></span>
            </label>
          </fieldset>
        </template>

        <template v-else-if="step.id === 'markets'">
          <h1 :id="'onb-step-title-' + uid" tabindex="-1">Tickers and AI assistance</h1>
          <div class="auth-field">
            <label class="onb-ticker-label">Preferred tickers <small>Up to 20 · type a company or ticker, Tab accepts</small>
              <TickerTextarea v-model="tickerText" :rows="2" placeholder="Apple, SPY, NVDA" :describedby="'onb-tickers-help-' + uid" />
            </label>
            <p :id="'onb-tickers-help-' + uid" class="auth-help">{{ parseTickers(tickerText).length }} valid · {{ parseTickers(tickerText).join(' ') || 'none yet' }}</p>
          </div>
          <label class="onb-check"><input type="checkbox" v-model="draft.seed_watchlist"><span>Create a “Getting started” watchlist with these tickers</span></label>
          <label class="onb-check"><input type="checkbox" v-model="draft.dashboard_markets"><span>Use them as my Dashboard market cards (until I edit the cards)</span></label>
          <fieldset class="onb-group">
            <legend>AI assistance</legend>
            <label v-for="item in AI_OPTIONS" :key="item.id" class="onb-tile">
              <input type="radio" :name="'onb-ai-' + uid" :value="item.id" v-model="draft.ai_assistance">
              <span><strong>{{ item.label }}</strong><small>{{ item.help }}</small></span>
            </label>
          </fieldset>
        </template>

        <template v-else>
          <h1 :id="'onb-step-title-' + uid" tabindex="-1">Review your setup</h1>
          <div v-if="recommendation" class="onb-rec" :data-mode="recommendation.mode" data-testid="onboarding-recommendation">
            <strong>{{ recommendation.mode === 'guided' ? 'Recommended default: ' + recommendation.label : 'Default workspace: ' + recommendation.label }}</strong>
            <p>{{ recommendation.reason }}</p>
            <small v-if="recommendation.mode === 'guided'">
              Guided Investing will be highlighted as your primary Dashboard option with the {{ recommendation.tierLabel }} tier pre-selected. Each paper portfolio still requires manual opt-in, and regular automated trading is disabled on opted-in portfolios.
            </small>
            <small v-else>
              Paper Trade automation stays your primary Dashboard option, and Guided Investing remains available in the top navigation whenever you want a passive portfolio.
            </small>
          </div>
          <dl class="onb-review">
            <div v-for="[label, value] in summary" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div>
          </dl>
          <p class="onb-note">Saving never starts automation, opts a portfolio into Guided Investing, links a brokerage, or changes paper or live execution settings.</p>
        </template>

        <p v-if="error" class="auth-alert" role="alert">{{ error }}</p>
        <div class="onb-actions">
          <button type="button" class="onb-skip" :disabled="saving" @click="emit('skip')">{{ editing ? 'Cancel' : 'Skip for now' }}</button>
          <span></span>
          <button v-if="stepIndex > 0" type="button" :disabled="saving" @click="go(-1)">Back</button>
          <button v-if="!last" type="button" class="auth-submit" @click="go(1)">Next</button>
          <button v-else type="button" class="auth-submit" :disabled="saving" @click="finish">{{ saving ? 'Saving…' : 'Save preferences' }}</button>
        </div>
      </section>
    </main>
  </div>
</template>

<style>
.onb-steps { display: grid; gap: 2px; margin: 0; padding: 0; list-style: none; }
.onb-steps button { display: flex; align-items: center; gap: 12px; width: 100%; padding: 9px 10px; border: 0; border-left: 2px solid transparent; border-radius: 0; background: transparent; color: #94a3b8; font: 600 13px/1.2 inherit; text-align: left; cursor: pointer; }
.onb-steps button:hover { color: #e2e8f0; background: #ffffff0a; }
.onb-steps button[aria-current="step"] { color: #f8fafc; border-left-color: #3b82f6; background: #ffffff10; }
.onb-steps button[data-done="true"] .onb-step-no { color: #4ade80; }
.onb-step-no { font-family: var(--term-mono); font-size: 11px; color: #64748b; }
.auth-shell .onb-card, .auth-shell .onb-topbar { width: min(680px, 100%); }
.auth-shell .onb-topbar { margin-bottom: 4vh; }
.onb-card h1 { margin: 10px 0 16px; outline: none; }
.onb-progress { height: 3px; background: var(--term-border); }
.onb-progress i { display: block; height: 100%; background: var(--term-accent); transition: width .2s; }
.onb-group { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 8px; margin: 0 0 16px; padding: 0; border: 0; }
.onb-group.onb-inline { grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); }
.onb-group legend { margin-bottom: 8px; padding: 0; font-size: 12px; font-weight: 700; color: var(--term-text); }
.onb-group legend small { margin-left: 6px; font-weight: 400; color: var(--term-text-dim); }
.onb-tile { position: relative; display: flex; gap: 9px; align-items: flex-start; padding: 10px 11px; border: 1px solid var(--term-border); border-radius: var(--term-radius); background: var(--term-surface-alt); cursor: pointer; }
.onb-tile:hover { border-color: var(--term-border-strong); }
.onb-tile:has(input:checked) { border-color: var(--term-accent); background: var(--term-accent-soft); box-shadow: inset 3px 0 0 var(--term-accent); }
.onb-tile:has(input:focus-visible) { outline: 2px solid var(--term-accent); outline-offset: 1px; }
.onb-tile input { margin: 2px 0 0; flex: none; accent-color: var(--term-accent); }
.onb-tile span { display: grid; gap: 3px; }
.onb-tile strong { font-size: 13px; }
.onb-tile small { font-size: 11.5px; color: var(--term-text-muted); line-height: 1.35; }
.onb-segment { display: flex; flex-wrap: wrap; gap: 0; }
.onb-segment legend { width: 100%; }
.onb-segment label { position: relative; cursor: pointer; }
.onb-segment input { position: absolute; opacity: 0; inset: 0; margin: 0; cursor: pointer; }
.onb-segment span { display: block; padding: 7px 14px; border: 1px solid var(--term-border-strong); margin-left: -1px; background: var(--term-surface); font-size: 13px; font-weight: 600; color: var(--term-text-muted); }
.onb-segment label:first-of-type span { margin-left: 0; border-radius: var(--term-radius) 0 0 var(--term-radius); }
.onb-segment label:last-of-type span { border-radius: 0 var(--term-radius) var(--term-radius) 0; }
.onb-segment input:checked + span { position: relative; z-index: 1; background: var(--term-accent); border-color: var(--term-accent); color: #fff; }
.onb-segment input:focus-visible + span { outline: 2px solid var(--term-accent); outline-offset: 2px; }
.onb-number { max-width: 340px; margin-bottom: 16px; }
.onb-check { display: flex; align-items: flex-start; gap: 8px; margin: 0 0 8px; font-size: 13px; cursor: pointer; }
.onb-check input { margin-top: 2px; accent-color: var(--term-accent); }
.onb-card .auth-field { margin-bottom: 12px; }
.onb-ticker-label { display: grid; gap: 5px; }
.onb-card .auth-field label small { font-weight: 400; color: var(--term-text-dim); }
.onb-card textarea { box-sizing: border-box; width: 100%; padding: 8px 10px; border: 1px solid var(--term-border-strong); border-radius: var(--term-radius); background: var(--term-surface); color: var(--term-text); font: 14px var(--term-mono); resize: vertical; }
.onb-note { margin: 6px 0 0; padding: 8px 10px; border-left: 3px solid var(--term-warn-border); background: var(--term-warn-soft); font-size: 12.5px; color: var(--term-text); }
.onb-rec { margin: 0 0 14px; padding: 10px 12px; border: 1px solid var(--term-border-strong); border-left: 3px solid var(--term-accent); border-radius: var(--term-radius); background: var(--term-accent-soft); }
.onb-rec strong { display: block; font-size: 13.5px; color: var(--term-text); }
.onb-rec p { margin: 4px 0; font-size: 13px; color: var(--term-text); }
.onb-rec small { display: block; font-size: 12px; color: var(--term-text-muted); line-height: 1.45; }
.onb-review { display: grid; margin: 0; border: 1px solid var(--term-border); border-radius: var(--term-radius); }
.onb-review div { display: grid; grid-template-columns: 150px 1fr; gap: 12px; padding: 8px 12px; border-top: 1px solid var(--term-border); font-size: 13px; }
.onb-review div:first-child { border-top: 0; }
.onb-review dt { font: 700 11px/1.6 var(--term-mono); letter-spacing: .06em; text-transform: uppercase; color: var(--term-text-muted); }
.onb-review dd { margin: 0; font-size: 13px; line-height: 1.45; }
.onb-actions { display: flex; align-items: center; gap: 8px; margin-top: 22px; padding-top: 16px; border-top: 1px solid var(--term-border); }
.onb-actions > span { flex: 1; }
.onb-actions button { height: 38px; padding: 0 16px; border: 1px solid var(--term-border-strong); border-radius: var(--term-radius); background: var(--term-surface); color: var(--term-text); font-weight: 600; cursor: pointer; }
.onb-actions .auth-submit { border-color: var(--term-accent); background: var(--term-accent); color: #fff; min-width: 120px; }
.onb-skip { border-color: transparent !important; background: transparent !important; color: var(--term-text-muted) !important; padding-left: 0 !important; }
@media (max-width: 820px) {
  .onb-steps { display: flex; overflow-x: auto; gap: 0; }
  .onb-steps button { white-space: nowrap; border-left: 0; border-bottom: 2px solid transparent; padding: 6px 8px; font-size: 12px; }
  .onb-steps button[aria-current="step"] { border-bottom-color: #3b82f6; }
  .onb-review div { grid-template-columns: 1fr; gap: 2px; }
}
</style>
