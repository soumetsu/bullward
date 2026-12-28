<script setup>
// Guided Investing for paper portfolios: index funds and bonds, rebalanced in whole shares. The page leads with where the
// plan stands and the one thing to do next; settings stay folded away. Nothing trades until a reviewed rebalance is applied.
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  CADENCES, DEFAULT_SETTINGS, DRIFT_ONLY, FEEL, FUNDS, KINDS, SYMBOLS, TIERS, allocationRows, day, difference,
  executeRebalance, fetchGuidedPlan, holdsFunds, investedValue, nextRebalance, openProposal, pauseGuidedPlan, planStatus,
  proposalSummary, proposalTotals, proposeRebalance, saveGuidedPlan, staleSymbols, tierById, weight,
} from '../guided.js'
import { money } from '../portfolioFormatting.js'
import { routeHref } from '../routes'
import ExplainButton from './ExplainButton.vue'

const REFRESH_MS = 30_000

const props = defineProps({
  portfolio: { type: Object, default: null },
  isLive: Boolean,
  preferredTier: { type: String, default: null },
})
const emit = defineEmits(['changed'])
const automationHref = routeHref('automation')

const overview = ref(null)
const form = reactive({ ...DEFAULT_SETTINGS })
const busy = ref(''), problem = ref(''), message = ref('')
const settingsOpen = ref(false), advancedOpen = ref(false)
let request, shownBook, timer, filled = {}

const blocked = computed(() => props.isLive ? 'Guided Investing is paper-only. Switch to PAPER to use it.'
  : !props.portfolio ? 'Choose a paper portfolio.'
    : props.portfolio.webull ? 'This portfolio is linked to Webull paper. Choose a local paper portfolio to use Guided Investing.' : '')
const plan = computed(() => overview.value?.plan ?? null)
const active = computed(() => plan.value?.status === 'active')
const automationConflict = computed(() => Boolean(props.portfolio?.automation) && !active.value)
const suggestedTier = computed(() => (props.preferredTier && tierById(props.preferredTier) ? props.preferredTier : DEFAULT_SETTINGS.tier))
const rows = computed(() => allocationRows(overview.value, form.tier))
const funded = computed(() => holdsFunds(overview.value))
const invested = computed(() => investedValue(rows.value))
const state = computed(() => planStatus(overview.value, money))
const proposal = computed(() => openProposal(overview.value))
const totals = computed(() => proposalTotals(proposal.value))
const stale = computed(() => staleSymbols(proposal.value, overview.value?.quotes))
const unsaved = computed(() => Boolean(plan.value) && (form.tier !== plan.value.tier
  || Number(form.drift_band_pct) !== plan.value.drift_band_pct || form.rebalance_cadence !== plan.value.rebalance_cadence
  || form.auto_deploy_cash !== plan.value.auto_deploy_cash))
const status = computed(() => plan.value
  ? `${tierById(plan.value.tier)?.label} · ${active.value ? 'Active' : 'Paused'}` : 'Not started')
const settingsSummary = computed(() => [tierById(plan.value?.tier)?.label,
  CADENCES.find(item => item.id === plan.value?.rebalance_cadence)?.label ?? 'No schedule'].join(' · '))
let calendar = DEFAULT_SETTINGS.rebalance_cadence      // the schedule to return to when "ignore the calendar" is unticked
const driftOnly = computed({
  get: () => form.rebalance_cadence === DRIFT_ONLY,
  set(on) {
    if (on) calendar = form.rebalance_cadence
    form.rebalance_cadence = on ? DRIFT_ONLY : calendar
  },
})
const saveLabel = computed(() => busy.value === 'save' ? 'Saving…' : !plan.value ? `Start ${tierById(form.tier)?.label} plan`
  : active.value ? 'Save changes' : unsaved.value ? 'Save and resume' : 'Resume plan')

function fillForm(saved) {
  for (const key of Object.keys(DEFAULT_SETTINGS)) {
    form[key] = saved?.[key] ?? (key === 'tier' ? suggestedTier.value : DEFAULT_SETTINGS[key])
  }
  filled = { ...form }
  showUnusual()
}
/** Settings away from the defaults are never hidden behind a closed fold. */
function showUnusual() {
  if (driftOnly.value || form.drift_band_pct !== DEFAULT_SETTINGS.drift_band_pct) advancedOpen.value = true
}
/** Whether somebody changed the form since the page filled it. */
const edited = () => Object.keys(DEFAULT_SETTINGS).some(key => form[key] !== filled[key])

async function load({ quiet = false } = {}) {
  request?.abort()
  if (blocked.value) return
  const pending = request = new AbortController()
  try {
    const found = await fetchGuidedPlan(props.portfolio.id, pending.signal)
    if (pending.signal.aborted) return
    // The form follows the saved plan, also one saved in another window, until something is changed here.
    const follows = plan.value ? !unsaved.value : !edited()
    const first = !overview.value, before = plan.value?.updated_at
    if (first) problem.value = ''            // an earlier read failed; this one did not
    overview.value = found
    if (follows && (first || found.plan?.updated_at !== before)) fillForm(found.plan)
  } catch (cause) {
    if (!pending.signal.aborted && !quiet) problem.value = cause.message
  }
}

/** Run one write for the portfolio on screen, then read it again. The buttons wait for both; a switched portfolio drops the answer. */
async function act(name, work, done) {
  if (busy.value || blocked.value) return
  const book = props.portfolio.id
  request?.abort()                       // a refresh that started before the write must not answer after it
  busy.value = name
  problem.value = message.value = ''
  let result, failure
  try { result = await work(book) } catch (cause) { failure = cause }
  if (book === shownBook) await load()
  busy.value = ''
  if (book !== shownBook) return
  if (failure) problem.value = failure.message
  else done?.(result)
}

/** Enter in a field sends the form as well; without a change that must not resume a paused plan. */
const submit = () => { if (!plan.value || unsaved.value) save() }
const save = () => act('save', book => saveGuidedPlan(book, form), () => {
  settingsOpen.value = false
  showUnusual()
  message.value = 'Plan saved. No trades were placed.'
  emit('changed')
})
const pause = () => act('pause', book => pauseGuidedPlan(book), () => {
  message.value = 'Plan paused. Automated trading can be used on this portfolio again.'
  emit('changed')
})
const review = () => act('review', book => proposeRebalance(book), result => {
  if (!result.needs_action) message.value = 'Nothing to trade right now.'
})
const apply = () => act('apply', () => executeRebalance(proposal.value.id), result => {
  message.value = `Done. ${orders(result.orders.length)} filled.`
  emit('changed')
})
const orders = count => `${count} paper order${count === 1 ? '' : 's'}`

/** A setting the browser refuses may sit in closed folds, where it cannot be shown. Open them before the browser points at it. */
function revealInvalid({ target }) {
  for (let fold = target.closest('details'); fold; fold = fold.parentElement.closest('details')) fold.open = true
}

// One watcher for all three: a switch usually changes the cash as well, and a second read would cancel the first.
watch([() => props.portfolio?.id, () => props.isLive, () => props.portfolio?.cash], ([book, live], [bookBefore, liveBefore]) => {
  if (book !== bookBefore || live !== liveBefore) {
    shownBook = book
    overview.value = null
    problem.value = message.value = ''
    settingsOpen.value = advancedOpen.value = false
    calendar = DEFAULT_SETTINGS.rebalance_cadence
    fillForm(null)
  } else if (busy.value) return              // the write reads the plan again itself
  load()
}, { immediate: true })
watch(() => props.preferredTier, () => { if (!plan.value && !busy.value && !edited()) fillForm(null) })
// Prices move while the page is open, so a running plan is read again while the page is visible. So is one that failed to load,
// but a first read still under way is left to finish: a quiet one in its place would not report a failure.
function refresh() {
  if ((active.value || (!overview.value && problem.value)) && !busy.value && !document.hidden) load({ quiet: true })
}
onMounted(() => { timer = setInterval(refresh, REFRESH_MS); document.addEventListener('visibilitychange', refresh) })
onBeforeUnmount(() => { clearInterval(timer); document.removeEventListener('visibilitychange', refresh); request?.abort(); shownBook = null })
</script>

<template>
  <section class="panel tool-panel guided" aria-label="Guided Investing plan" data-testid="guided-investing" :aria-busy="Boolean(busy)">
    <p v-if="blocked" role="status" data-testid="guided-blocked">{{ blocked }}</p>
    <template v-else>
      <p v-if="automationConflict" role="status" class="guided-conflict" data-testid="guided-automation-conflict">
        Automated trading is running on {{ portfolio.name }}. Stop it in <a :href="automationHref">Paper Trade automation</a> first,
        or choose another portfolio.
      </p>

      <header class="guided-head">
        <div>
          <p v-if="overview" class="guided-plan" data-testid="guided-status">{{ status }}</p>
          <template v-if="state">
            <h2 data-testid="guided-state" :data-state="overview.check.state">{{ state.title }}</h2>
            <p class="guided-lead">{{ state.detail }}</p>
          </template>
          <template v-else-if="overview">
            <h2>Choose your mix</h2>
            <p class="guided-lead">More stocks means more room to grow and bigger swings along the way. You can change it later.</p>
          </template>
          <p v-else-if="!problem" role="status">Loading plan…</p>
        </div>
        <span v-if="plan" class="guided-actions">
          <button v-if="state?.action && !proposal" type="button" class="primary-action" :disabled="Boolean(busy) || unsaved" data-testid="guided-propose-btn" @click="review">{{ busy === 'review' ? 'Preparing…' : state.action }}</button>
          <button v-if="active" type="button" :disabled="Boolean(busy)" data-testid="guided-pause-btn" @click="pause">{{ busy === 'pause' ? 'Pausing…' : 'Pause plan' }}</button>
          <button v-else-if="!unsaved" type="button" class="primary-action" :disabled="Boolean(busy) || automationConflict" data-testid="guided-resume-btn" @click="save">{{ saveLabel }}</button>
        </span>
      </header>

      <p v-if="problem" role="alert">{{ problem }} <button v-if="!overview" type="button" @click="problem = ''; load()">Retry</button></p>
      <p v-if="message" role="status" class="guided-message">{{ message }}</p>
      <p v-if="unsaved" class="guided-note" data-testid="guided-unsaved">You changed the plan settings but have not saved them.
        <button type="submit" form="guided-form" class="link" :disabled="Boolean(busy) || automationConflict" data-testid="guided-unsaved-save">{{ saveLabel }}</button>
        <button type="button" class="link" :disabled="Boolean(busy)" @click="fillForm(plan)">Discard changes</button></p>

      <section v-if="proposal" class="guided-review" aria-labelledby="guided-review-title">
        <h3 id="guided-review-title">Review your trades</h3>
        <p class="guided-note" data-testid="guided-proposal-summary">{{ proposalSummary(proposal, !funded) }}</p>
        <div class="table-scroll">
          <table data-testid="guided-proposal-table">
            <thead><tr><th scope="col">Fund</th><th scope="col">Action</th><th scope="col">Shares</th><th scope="col" class="wide-only">Est. price</th><th scope="col">Est. total</th></tr></thead>
            <tbody>
              <tr v-for="trade in proposal.trades" :key="trade.side + trade.symbol">
                <th scope="row">{{ trade.symbol }}<small>{{ FUNDS[trade.symbol] }}</small></th>
                <td :class="trade.side === 'buy' ? 'gain' : 'loss'">{{ trade.side === 'buy' ? 'Buy' : 'Sell' }}</td><td>{{ trade.quantity }}</td>
                <td class="wide-only">{{ money(Number(trade.estimated_price)) }}</td><td>{{ money(Number(trade.estimated_value)) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="guided-note"><template v-if="totals.sold">Sells {{ money(totals.sold) }} · </template>Buys {{ money(totals.bought) }} · Cash left {{ totals.cashAfter === null ? '—' : money(totals.cashAfter) }}. Estimates include trading costs.</p>
        <p v-if="stale.length" class="guided-note" data-testid="guided-stale">Waiting for a current price for {{ stale.join(', ') }}. Orders fill only in regular market hours, 9:30 AM to 4:00 PM ET on trading days.</p>
        <span class="guided-actions">
          <button type="button" class="primary-action" :disabled="Boolean(busy) || unsaved || stale.length > 0" data-testid="guided-execute-btn" @click="apply">{{ busy === 'apply' ? 'Placing…' : `Place ${orders(proposal.trades.length)}` }}</button>
          <button type="button" :disabled="Boolean(busy) || unsaved" data-testid="guided-review-again-btn" @click="review">{{ busy === 'review' ? 'Updating…' : 'Update prices' }}</button>
        </span>
      </section>

      <template v-if="plan">
        <dl class="guided-facts" data-testid="guided-facts">
          <div><dt>Invested</dt><dd data-testid="guided-invested">{{ invested === null ? '—' : money(invested) }}</dd></div>
          <div><dt>Cash</dt><dd>{{ money(Number(overview.cash)) }}</dd></div>
          <div><dt>Next rebalance</dt><dd data-testid="guided-next">{{ nextRebalance(overview) }}</dd></div>
          <div v-if="plan.last_rebalanced_at"><dt>Last rebalance</dt><dd>{{ day(plan.last_rebalanced_at) }}</dd></div>
        </dl>

        <h3>Your funds</h3>
        <div class="table-scroll">
          <table data-testid="guided-allocation-table">
            <thead><tr><th scope="col">Fund</th><th scope="col" class="wide-only">Shares</th><th scope="col" class="wide-only">Price</th><th scope="col">Value</th>
              <th scope="col">Current</th><th scope="col">Target</th><th scope="col"><span class="wide-text">Difference from target</span><span class="narrow-text">Diff.</span></th></tr></thead>
            <tbody>
              <tr v-for="row in rows" :key="row.symbol" :data-symbol="row.symbol">
                <th scope="row">{{ row.symbol }}<small>{{ row.name }}</small></th>
                <td class="wide-only">{{ row.shares }}</td>
                <td class="wide-only">{{ row.price === null ? '—' : money(Number(row.price)) }}</td>
                <td>{{ row.value === null ? '—' : money(row.value) }}</td>
                <td>{{ weight(row.current) }}</td>
                <td>{{ weight(row.target) }}</td>
                <td :class="{ outside: row.outside }">{{ difference(row.drift) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="overview.other_holdings?.length" class="guided-note">Also in this portfolio, not part of the plan and never traded by it: {{ overview.other_holdings.join(', ') }}.</p>
      </template>

      <component :is="plan ? 'details' : 'div'" v-if="overview" class="guided-settings" data-testid="guided-settings" :open="plan ? settingsOpen : undefined" @toggle="settingsOpen = $event.target.open">
        <summary v-if="plan"><strong>Plan settings</strong> <span>{{ settingsSummary }}</span></summary>
        <form id="guided-form" data-testid="guided-form" @submit.prevent="submit" @invalid.capture="revealInvalid">
          <p v-if="!plan && preferredTier" class="guided-note" data-testid="guided-preferred-tier-note">
            <strong>{{ tierById(suggestedTier)?.label }}</strong> is selected to match your trading preferences.
          </p>
          <fieldset class="tiers" data-testid="guided-tier-selector" :disabled="Boolean(busy)">
            <legend :class="{ 'visually-hidden': !plan }">Mix</legend>
            <label v-for="tier in TIERS" :key="tier.id" class="tier" :class="{ chosen: form.tier === tier.id }">
              <span class="tier-name"><input v-model="form.tier" type="radio" name="guided-tier" :value="tier.id"> {{ tier.label }}</span>
              <span class="tier-split">{{ tier.description }}</span>
              <small>{{ FEEL[tier.id] }}</small>
              <span v-for="symbol in SYMBOLS" :key="symbol" class="bar-row">
                <span>{{ KINDS[symbol] }}</span>
                <span class="bar" aria-hidden="true"><i :style="{ width: tier.targets[symbol] + '%' }" /></span>
                <span class="bar-value">{{ tier.targets[symbol] }}%</span>
              </span>
            </label>
          </fieldset>

          <fieldset class="options" :disabled="Boolean(busy)">
            <legend class="visually-hidden">Options</legend>
            <label>Suggest a rebalance
              <select v-if="driftOnly" disabled><option>Only when off target</option></select>
              <select v-else v-model="form.rebalance_cadence" data-testid="guided-cadence">
                <option v-for="item in CADENCES" :key="item.id" :value="item.id">{{ item.label }}</option>
              </select></label>
            <label class="check"><input v-model="form.auto_deploy_cash" type="checkbox"> Suggest investing idle cash</label>
          </fieldset>

          <details class="advanced" data-testid="guided-advanced" :open="advancedOpen" @toggle="advancedOpen = $event.target.open">
            <summary>Advanced</summary>
            <fieldset class="options" :disabled="Boolean(busy)">
              <legend class="visually-hidden">Advanced options</legend>
              <span class="limit"><label for="guided-drift">Also suggest one when a fund is off target by</label>
                <span><input id="guided-drift" v-model="form.drift_band_pct" type="number" min="0.5" max="25" step="0.5" required> points
                  <ExplainButton term="drift band" section="Guided Investing" /></span></span>
              <label class="check"><input v-model="driftOnly" type="checkbox" data-testid="guided-drift-only"> Ignore the calendar and use only this limit</label>
            </fieldset>
          </details>

          <p v-if="!plan" class="guided-note">Starting a plan places no trades. While it is active, automated trading is off for {{ portfolio.name }}.</p>
          <span v-if="!plan || active || unsaved" class="guided-actions">
            <button type="submit" :class="{ 'primary-action': !plan || unsaved }" :disabled="Boolean(busy) || automationConflict || Boolean(plan && !unsaved)" data-testid="guided-save-btn">{{ saveLabel }}</button>
          </span>
        </form>
      </component>

      <template v-if="overview?.distributions?.length">
        <h3>Dividends and interest</h3>
        <div class="table-scroll">
          <table data-testid="guided-distributions">
            <thead><tr><th scope="col">Paid</th><th scope="col">Fund</th><th scope="col">Type</th><th scope="col" class="wide-only">Per share</th><th scope="col">Shares</th><th scope="col">Received</th></tr></thead>
            <tbody>
              <tr v-for="item in overview.distributions" :key="item.id">
                <th scope="row">{{ day(item.pay_date) }}</th><td>{{ item.symbol }}</td><td class="kind">{{ item.kind }}</td>
                <td class="wide-only">${{ Number(item.amount_per_share).toFixed(4) }}</td><td>{{ item.shares }}</td><td>{{ money(item.total_amount) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.guided { min-width:0; font-variant-numeric:tabular-nums; }
.guided-head { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px 24px; }
.guided-head > div { flex:1 1 320px; min-width:0; }
.guided-head h2 { margin:0; font-size:22px; }
.guided-plan { margin:0 0 4px; font-size:13px; color:var(--term-text-muted); }
.guided-lead { margin:4px 0 0; font-size:14px; line-height:1.5; }
.guided h3 { margin:20px 0 8px; font-size:14px; }
.guided-note { margin:8px 0; font-size:13px; line-height:1.5; color:var(--term-text-muted); }
.guided-message { margin:12px 0 0; padding:8px 12px; border-left:3px solid var(--term-pos); font-size:13px; }
.guided-conflict { margin:0 0 14px; padding:8px 12px; border-left:3px solid var(--term-warn-border); background:var(--term-warn-soft); font-size:13px; }
.guided-actions { display:flex; flex-wrap:wrap; gap:8px; }
/* One main action at a time, and it looks like it in both themes. */
#app .guided .primary-action, :global([data-theme=dark] #app .guided .primary-action) { background:#1d4ed8; border-color:#1d4ed8; color:#fff; }
#app .guided .primary-action:hover:enabled, :global([data-theme=dark] #app .guided .primary-action:hover:enabled) { background:#1e40af; border-color:#1e40af; color:#fff; }
#app .guided .guided-actions button:not(.primary-action) { font-weight:500; }
.guided-review { margin:16px 0 0; padding:14px 16px; border:1px solid var(--term-border-strong); border-radius:4px; }
.guided .guided-review h3 { margin:0; }
.guided-facts { display:flex; flex-wrap:wrap; gap:12px 40px; margin:18px 0 0; padding-top:14px; border-top:1px solid var(--term-border); }
.guided-facts dt { font-size:12px; color:var(--term-text-muted); }
.guided-facts dd { margin:2px 0 0; font-size:16px; font-weight:600; }
#app .guided .link { min-height:0; margin-left:8px; padding:0; border:0; background:none; color:var(--term-accent-hover); font:inherit; text-decoration:underline; }
fieldset { min-width:0; margin:0; padding:0; border:0; }
.tiers { display:grid; grid-template-columns:repeat(auto-fit, minmax(min(100%, 230px), 1fr)); gap:8px; margin:14px 0; }
.tiers legend { margin-bottom:6px; padding:0; font-size:13px; font-weight:600; }
.tier { display:grid; align-content:start; gap:5px; min-width:0; padding:12px 14px; border:1px solid var(--term-border-strong); border-radius:4px; cursor:pointer; }
.tier:hover { background:var(--term-hover); }
.tier.chosen { border-color:var(--term-accent); box-shadow:inset 0 0 0 1px var(--term-accent); }
.tier-name { display:flex; align-items:center; gap:8px; font-size:15px; font-weight:600; }
.tier-split { font-size:13px; }
.tier small { min-height:2.8em; font-size:12px; line-height:1.4; color:var(--term-text-muted); }
.bar-row { display:grid; grid-template-columns:7.5em minmax(24px, 1fr) 2.8em; align-items:center; gap:6px; font-size:12px; }
.bar { height:6px; background:rgb(128 128 128 / 18%); }
.bar i { display:block; height:100%; background:var(--term-text-muted); }
.chosen .bar i { background:var(--term-accent); }
.bar-value { text-align:right; }
.guided-settings { margin-top:20px; }
details.guided-settings { padding-top:14px; border-top:1px solid var(--term-border); }
summary { cursor:pointer; font-size:14px; }
summary span { margin-left:8px; font-size:13px; color:var(--term-text-muted); }
.options { display:flex; flex-wrap:wrap; align-items:end; gap:12px 24px; }
.options label { display:grid; gap:4px; min-width:0; font-size:13px; }
.options label.check { display:flex; align-items:center; gap:8px; min-height:39px; }
.options select, .options input[type=number] { padding:8px; border:1px solid var(--term-border-strong); border-radius:4px; font:inherit; }
.options input[type=number] { width:5.5em; }
.limit { display:grid; gap:4px; font-size:13px; }
.advanced { margin:14px 0; }
.advanced summary { font-size:13px; color:var(--term-text-muted); }
.advanced .options { margin-top:10px; }
.visually-hidden { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
.table-scroll { max-width:100%; }
table { font-size:13px; }
th, td { padding:7px 10px; }
tbody th { text-align:left; }
th small { display:block; font-weight:400; }
.outside { font-weight:700; color:var(--term-warn); }
.kind { text-transform:capitalize; }
#app .guided .gain { color:var(--term-pos); }
#app .guided .loss { color:var(--term-neg); }
#app .guided .outside { color:var(--term-warn); }
.narrow-text { display:none; }
@media (max-width:650px) {
  table { font-size:12px; } th, td { padding:6px 4px; } th small, .wide-only, .wide-text { display:none; } .narrow-text { display:inline; }
  .guided-facts { gap:10px 24px; } .guided-review { padding:12px 10px; }
}
</style>
