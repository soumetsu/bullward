<script setup>
// Prompt 93D: Guided Investing for paper portfolios. Index funds and bonds, rebalanced in whole shares.
// Nothing trades until a reviewed rebalance is applied.
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  CADENCES, DEFAULT_SETTINGS, SYMBOLS, TIERS, allocationRows, bandLabel, drift, executeRebalance, fetchGuidedPlan,
  openProposal, pauseGuidedPlan, proposalSummary, proposalTotals, proposeRebalance, saveGuidedPlan, staleSymbols,
  tierById, weight,
} from '../guided.js'
import { money } from '../portfolioFormatting.js'
import { routeHref } from '../routes'

const props = defineProps({
  portfolio: { type: Object, default: null },
  isLive: Boolean,
  preferredTier: { type: String, default: null },
})
const emit = defineEmits(['changed'])
const automationHref = routeHref('automation')

const overview = ref(null), proposal = ref(null)
const form = reactive({ ...DEFAULT_SETTINGS })
const busy = ref(''), problem = ref(''), message = ref('')
let request, shownBook

const blocked = computed(() => props.isLive ? 'Guided Investing is paper-only. Switch to PAPER to use it.'
  : !props.portfolio ? 'Choose a paper portfolio.'
    : props.portfolio.webull ? 'Guided Investing uses the local paper ledger. This portfolio is linked to Webull paper.' : '')
const plan = computed(() => overview.value?.plan ?? null)
const automationConflict = computed(() => Boolean(props.portfolio?.automation) && plan.value?.status !== 'active')
const suggestedTier = computed(() => (props.preferredTier && tierById(props.preferredTier) ? props.preferredTier : DEFAULT_SETTINGS.tier))
const rows = computed(() => allocationRows(overview.value, form.tier))
const totals = computed(() => proposalTotals(proposal.value))
const stale = computed(() => staleSymbols(proposal.value, overview.value?.quotes))
const unsaved = computed(() => Boolean(plan.value) && (form.tier !== plan.value.tier
  || Number(form.drift_band_pct) !== plan.value.drift_band_pct || form.rebalance_cadence !== plan.value.rebalance_cadence
  || form.auto_deploy_cash !== plan.value.auto_deploy_cash))
const status = computed(() => {
  if (!plan.value) return 'Not opted in'
  const last = plan.value.last_rebalanced_at
  return [tierById(plan.value.tier)?.label, plan.value.status === 'active' ? 'Active' : 'Paused',
    last ? `Last rebalanced ${last.slice(0, 10)}` : 'Not funded yet'].join(' · ')
})

function fillForm(saved) {
  for (const key of Object.keys(DEFAULT_SETTINGS)) {
    form[key] = saved?.[key] ?? (key === 'tier' ? suggestedTier.value : DEFAULT_SETTINGS[key])
  }
}

async function load({ resetForm = false } = {}) {
  request?.abort()
  if (blocked.value) return
  const pending = request = new AbortController()
  try {
    const found = await fetchGuidedPlan(props.portfolio.id, pending.signal)
    if (pending.signal.aborted) return
    overview.value = found
    proposal.value = openProposal(found)
    if (resetForm) fillForm(found.plan)
  } catch (cause) {
    if (!pending.signal.aborted) problem.value = cause.message
  }
}

/** Run one write for the portfolio on screen, then read it again. A switched portfolio drops the answer. */
async function act(name, work, done, { resetForm = false } = {}) {
  if (busy.value || blocked.value) return
  const book = props.portfolio.id
  busy.value = name
  problem.value = ''
  message.value = ''
  let result, failure
  try { result = await work(book) } catch (cause) { failure = cause }
  busy.value = ''
  if (book !== shownBook) return
  await load({ resetForm: resetForm && !failure })
  if (failure) problem.value = failure.message
  else done?.(result)
}

const save = () => act('save', book => saveGuidedPlan(book, form), () => {
  message.value = 'Guided Investing active on this portfolio. Regular automated trading is disabled while this plan is active.'
  emit('changed')
}, { resetForm: true })
const pause = () => act('pause', book => pauseGuidedPlan(book), () => {
  message.value = 'Guided Investing paused. Regular automated trading can now be used on this portfolio.'
  emit('changed')
})
const review = () => act('review', book => proposeRebalance(book), result => {
  if (!result.needs_action) message.value = 'No trades needed.'
})
const apply = () => act('apply', () => executeRebalance(proposal.value.id), result => {
  message.value = `Rebalance applied: ${result.orders.length} paper order${result.orders.length === 1 ? '' : 's'} filled.`
  emit('changed')
})

watch([() => props.portfolio?.id, () => props.isLive], () => {
  shownBook = props.portfolio?.id
  overview.value = proposal.value = null
  problem.value = message.value = ''
  fillForm(null)
  load({ resetForm: true })
}, { immediate: true })
watch(() => props.preferredTier, () => {
  if (!plan.value && !busy.value) form.tier = suggestedTier.value
})
watch(() => props.portfolio?.cash, (cash, before) => { if (before !== undefined && cash !== before && !busy.value) load() })
onBeforeUnmount(() => request?.abort())
</script>

<template>
  <section class="panel tool-panel guided" aria-labelledby="guided-title" data-testid="guided-investing" :aria-busy="Boolean(busy)">
    <header class="guided-head">
      <h2 id="guided-title">Guided Investing</h2>
      <p v-if="!blocked" data-testid="guided-status">{{ status }}</p>
    </header>

    <p v-if="blocked" role="status" data-testid="guided-blocked">{{ blocked }}</p>
    <template v-else>
      <p class="guided-note">
        Passive index funds and bonds in a local paper portfolio. Whole shares only; nothing trades until you apply a review.
        <strong>Opt in per portfolio:</strong> while Guided Investing is active on {{ portfolio.name }}, regular automated trading is disabled for it.
      </p>
      <p v-if="automationConflict" role="status" class="guided-conflict" data-testid="guided-automation-conflict">
        Regular automated trading is currently active on {{ portfolio.name }}. Stop it in
        <a :href="automationHref">Paper Trade automation</a> before opting this portfolio into Guided Investing.
      </p>
      <p v-else-if="!plan && preferredTier" class="guided-note" data-testid="guided-preferred-tier-note">
        Pre-selected from your account preferences: <strong>{{ tierById(suggestedTier)?.label }}</strong>. Choose any tier and click Opt in to start.
      </p>

      <fieldset class="tiers" data-testid="guided-tier-selector" :disabled="Boolean(busy)">
        <legend>Target mix</legend>
        <label v-for="tier in TIERS" :key="tier.id" class="tier" :class="{ chosen: form.tier === tier.id }">
          <span class="tier-name"><input v-model="form.tier" type="radio" name="guided-tier" :value="tier.id"> {{ tier.label }}</span>
          <small>{{ tier.description }}</small>
          <span v-for="symbol in SYMBOLS" :key="symbol" class="bar-row">
            <span>{{ symbol }}</span>
            <span class="bar" aria-hidden="true"><i :style="{ width: tier.targets[symbol] + '%' }" /></span>
            <span class="bar-value">{{ tier.targets[symbol] }}%</span>
          </span>
        </label>
      </fieldset>

      <form class="guided-settings" @submit.prevent="save">
        <label>Drift band (±%)<input v-model="form.drift_band_pct" type="number" min="0.5" max="25" step="0.5" required></label>
        <label>Rebalance<select v-model="form.rebalance_cadence">
          <option v-for="item in CADENCES" :key="item.id" :value="item.id">{{ item.label }}</option>
        </select></label>
        <label class="check"><input v-model="form.auto_deploy_cash" type="checkbox"> Put idle cash into underweight funds</label>
        <span class="guided-actions">
          <button type="submit" :disabled="Boolean(busy) || automationConflict" data-testid="guided-save-btn">{{ busy === 'save' ? 'Saving…' : plan ? plan.status === 'paused' ? 'Resume plan' : 'Save changes' : 'Opt in & start plan' }}</button>
          <button v-if="plan?.status === 'active'" type="button" :disabled="Boolean(busy)" data-testid="guided-pause-btn" @click="pause">Pause</button>
        </span>
      </form>

      <p v-if="problem" role="alert">{{ problem }} <button v-if="!overview" type="button" @click="problem = ''; load({ resetForm: true })">Retry</button></p>
      <p v-if="message" role="status">{{ message }}</p>

      <div class="section-head">
        <h3>Allocation</h3>
        <span v-if="overview">Cash {{ money(Number(overview.cash)) }}<template v-if="overview.drift"> ({{ weight(overview.drift.cash_pct) }})</template>
          <template v-if="plan"> · Band {{ bandLabel(plan.drift_band_pct) }}</template></span>
      </div>
      <p v-if="unsaved" class="guided-note">The table shows the saved plan. Save changes to compare against the new settings.</p>
      <div class="table-scroll">
        <table data-testid="guided-allocation-table">
          <thead><tr><th scope="col">Fund</th><th scope="col" class="wide-only">Shares</th><th scope="col" class="wide-only">Last</th><th scope="col">Value</th>
            <th scope="col">Current</th><th scope="col">Target</th><th scope="col">Drift</th></tr></thead>
          <tbody>
            <tr v-for="row in rows" :key="row.symbol" :data-symbol="row.symbol">
              <th scope="row">{{ row.symbol }}<small>{{ row.name }}</small></th>
              <td class="wide-only">{{ row.shares }}</td>
              <td class="wide-only">{{ row.price === null ? '—' : money(Number(row.price)) }}</td>
              <td>{{ row.value === null ? '—' : money(row.value) }}</td>
              <td>{{ weight(row.current) }}</td>
              <td>{{ weight(row.target) }}</td>
              <td :class="{ outside: row.outside }">{{ drift(row.drift) }}<small v-if="row.outside">Outside band</small></td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="overview?.missing_prices?.length" class="guided-note">Waiting for a price: {{ overview.missing_prices.join(', ') }}.</p>
      <p v-if="overview?.other_holdings?.length" class="guided-note">Outside the plan and never traded by it: {{ overview.other_holdings.join(', ') }}.</p>

      <div class="section-head">
        <h3>Rebalance</h3>
        <button type="button" :disabled="Boolean(busy) || plan?.status !== 'active' || unsaved" data-testid="guided-propose-btn" @click="review">{{ busy === 'review' ? 'Reviewing…' : 'Review Rebalance' }}</button>
      </div>
      <template v-if="proposal">
        <p class="summary" data-testid="guided-proposal-summary">{{ proposalSummary(proposal) }}</p>
        <div class="table-scroll">
          <table data-testid="guided-proposal-table">
            <thead><tr><th scope="col">Side</th><th scope="col">Fund</th><th scope="col">Shares</th><th scope="col">Est. price</th><th scope="col">Est. value</th></tr></thead>
            <tbody>
              <tr v-for="trade in proposal.trades" :key="trade.side + trade.symbol">
                <th scope="row" :class="trade.side === 'buy' ? 'gain' : 'loss'">{{ trade.side === 'buy' ? 'BUY' : 'SELL' }}</th>
                <td>{{ trade.symbol }}</td><td>{{ trade.quantity }}</td>
                <td>{{ money(Number(trade.estimated_price)) }}</td><td>{{ money(Number(trade.estimated_value)) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="guided-note">Sells {{ money(totals.sold) }} · Buys {{ money(totals.bought) }} · Cash after {{ totals.cashAfter === null ? '—' : money(totals.cashAfter) }}. Estimates include spread and slippage.</p>
        <p v-if="stale.length" class="guided-note">Applying needs a current regular-session trade for {{ stale.join(', ') }}.</p>
        <button type="button" class="primary-action" :disabled="Boolean(busy) || unsaved" data-testid="guided-execute-btn" @click="apply">{{ busy === 'apply' ? 'Applying…' : 'Apply Rebalance' }}</button>
      </template>

      <div class="section-head"><h3>Distributions &amp; Yield</h3></div>
      <div class="table-scroll">
        <table data-testid="guided-distributions">
          <thead><tr><th scope="col">Pay date</th><th scope="col">Fund</th><th scope="col">Type</th><th scope="col" class="wide-only">Per share</th><th scope="col">Shares</th><th scope="col">Credited</th></tr></thead>
          <tbody>
            <tr v-for="item in overview?.distributions ?? []" :key="item.id">
              <th scope="row">{{ item.pay_date }}</th><td>{{ item.symbol }}</td><td class="kind">{{ item.kind }}</td>
              <td class="wide-only">${{ Number(item.amount_per_share).toFixed(4) }}</td><td>{{ item.shares }}</td><td>{{ money(item.total_amount) }}</td>
            </tr>
            <tr v-if="!overview?.distributions?.length"><td colspan="6" class="empty">None recorded.</td></tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>

<style scoped>
.guided { min-width:0; font-variant-numeric:tabular-nums; }
.guided-head { display:flex; flex-wrap:wrap; align-items:baseline; justify-content:space-between; gap:4px 16px; }
.guided-head p { margin:0; font-size:13px; }
h3 { margin:0; font-size:14px; }
.guided-note { margin:8px 0; font-size:12px; line-height:1.5; opacity:.8; }
.guided-conflict { margin:8px 0 12px; padding:8px 12px; border-left:3px solid #d97706; background:rgb(217 119 6 / 10%); font-size:13px; }
.tiers { display:grid; grid-template-columns:repeat(auto-fit, minmax(min(100%, 140px), 1fr)); gap:8px; margin:14px 0; padding:0; border:0; min-width:0; }
.tiers legend { padding:0; margin-bottom:6px; font-size:13px; font-weight:600; }
.tier { display:grid; align-content:start; gap:5px; min-width:0; padding:10px 12px; border:1px solid rgb(128 128 128 / 30%); border-radius:4px; cursor:pointer; }
.tier.chosen { border-color:#286b55; box-shadow:inset 0 2px 0 #286b55; }
.tier-name { display:flex; align-items:center; gap:6px; font-size:13px; font-weight:600; }
.tier small { min-height:2.6em; }
.bar-row { display:grid; grid-template-columns:3.4em minmax(24px, 1fr) 2.8em; align-items:center; gap:6px; font-size:11px; }
.bar { height:6px; background:rgb(128 128 128 / 18%); }
.bar i { display:block; height:100%; background:#286b55; }
.bar-value { text-align:right; }
.guided-settings { display:flex; flex-wrap:wrap; align-items:end; gap:10px 16px; margin:0 0 14px; }
.guided-settings label { display:grid; gap:4px; font-size:12px; min-width:0; }
.guided-settings input[type=number] { width:8em; padding:8px; font:inherit; border:1px solid rgb(128 128 128 / 40%); border-radius:4px; }
.guided-settings label.check { display:flex; align-items:center; gap:7px; padding-bottom:9px; }
.guided-actions { display:flex; flex-wrap:wrap; gap:8px; }
.section-head { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px 16px; margin:18px 0 8px; padding-top:12px; border-top:1px solid rgb(128 128 128 / 25%); font-size:13px; }
.table-scroll { max-width:100%; }
table { font-size:13px; }
.summary { margin:0 0 8px; font-size:13px; font-weight:600; }
th, td { padding:7px 10px; }
tbody th { text-align:left; }
th small { display:block; font-weight:400; }
td small { display:block; font-size:10px; }
.outside { font-weight:700; color:#8a5300; }
.kind { text-transform:capitalize; }
.empty { text-align:left; }
.gain { color:#087247; }
.loss { color:#ab3434; }
:global([data-theme=dark] #app .guided .tier.chosen) { border-color:#d4d4d4; box-shadow:inset 0 2px 0 #d4d4d4; }
:global([data-theme=dark] #app .guided .bar i) { background:#a3a3a3; }
:global([data-theme=dark] #app .guided .outside) { color:#fbbf24; }
:global([data-theme=dark] #app .guided .gain) { color:#4ade80; }
:global([data-theme=dark] #app .guided .loss) { color:#f87171; }
@media (max-width:650px) { table { font-size:12px; } th, td { padding:6px 4px; } th small, .wide-only { display:none; } .tier { padding:8px; } }
</style>
