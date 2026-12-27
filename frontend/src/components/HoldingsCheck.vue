<script setup>
// Prompt 92: the Trade Analyzer's check of everything one account holds. Fixed rules in the backend set each status and
// OpenAI explains the result. Never places an order.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { postJson, requestJson } from '../api'
import { gainText, tone } from '../compare'
import { contractLabel } from '../contractLabel'
import { IS_LIVE } from '../environment'
import { LIVE_CHECK_URL, PAPER_CHECK_URL, STATUSES, aiProblem, firstToCheck, share, whole } from '../holdingsCheck'
import { LIVE_ACCOUNTS_URL } from '../liveAccounts'
import { money } from '../portfolioFormatting'
import PortfolioSwitcher from './PortfolioSwitcher.vue'

const props = defineProps({ portfolio: Object, portfolios: { type: Array, default: () => [] } })
const emit = defineEmits(['analyze'])
const chosen = ref('')
const accounts = ref(IS_LIVE ? null : [])       // LIVE accounts, null while they load
const problem = ref(''), checking = ref(false), result = ref(null)
let request

const book = computed(() => IS_LIVE ? null : props.portfolios.find(item => item.id === chosen.value) ?? null)
const ready = computed(() => IS_LIVE ? Boolean(accounts.value?.length) : Boolean(book.value))
const totals = computed(() => result.value?.totals)
const rows = computed(() => (result.value?.holdings ?? []).map(row => ({
  ...row, name: row.kind === 'option' ? contractLabel(row.symbol) : row.symbol, state: STATUSES[row.status],
})))
const counts = computed(() => Object.entries(STATUSES).map(([id, { label, tone }]) => ({ id, label, tone, ...totals.value?.by_status[id] })).filter(item => item.count))
const attention = computed(() => rows.value.filter(row => row.status === 'review' || row.status === 'watch').length)

function forget() {
  request?.abort()
  checking.value = false
  result.value = null
  problem.value = ''
}
async function check() {
  if (checking.value || !ready.value) return
  forget()
  const pending = request = new AbortController()
  checking.value = true
  try {
    const found = IS_LIVE ? await postJson(LIVE_CHECK_URL, { account: chosen.value }, pending.signal)
      : await postJson(PAPER_CHECK_URL, { portfolio_id: chosen.value }, pending.signal)
    if (pending.signal.aborted) return
    result.value = found
  } catch (cause) {
    if (pending.signal.aborted) return
    problem.value = cause.message
  }
  checking.value = false
}
async function loadAccounts() {
  problem.value = ''
  try {
    accounts.value = (await requestJson(LIVE_ACCOUNTS_URL)).accounts.filter(item => item.status === 'active')
    chosen.value = accounts.value.length === 1 ? accounts.value[0].id : 'all'
  } catch (cause) { problem.value = cause.message }
}
// The portfolios arrive after the page. The choice stays the user's own as long as that portfolio exists.
watch(() => props.portfolios, list => {
  if (!IS_LIVE && !list.some(item => item.id === chosen.value)) chosen.value = firstToCheck(list, props.portfolio?.id)
}, { immediate: true })
watch(chosen, forget)
onMounted(() => { if (IS_LIVE) loadAccounts() })
onBeforeUnmount(() => request?.abort())
</script>

<template>
  <section class="panel tool-panel holdings-check" aria-labelledby="holdings-check-title" data-testid="holdings-check" :aria-busy="checking">
    <h2 id="holdings-check-title">Check my holdings</h2>
    <p class="holdings-about">Looks at every stock in one account: its trend, its year against the S&amp;P 500, your gain or loss, its size and upcoming earnings.
      Made for stocks you keep yourself. It is not advice to sell.</p>
    <form class="holdings-pick" @submit.prevent="check">
      <label v-if="IS_LIVE">Account
        <select v-model="chosen" :disabled="!accounts?.length" data-testid="holdings-account">
          <option value="all">All LIVE accounts</option>
          <option v-for="item in accounts ?? []" :key="item.id" :value="item.id">{{ item.name }}</option>
        </select></label>
      <PortfolioSwitcher v-else v-model="chosen" label="Portfolio to check" :portfolios="portfolios" />
      <button class="primary-action" :disabled="!ready || checking" data-testid="holdings-run">{{ checking ? 'Checking…' : result ? 'Check again' : 'Check holdings' }}</button>
      <button v-if="checking" type="button" @click="forget">Cancel</button>
    </form>
    <p v-if="book?.automation" class="holdings-automated" data-testid="holdings-automated">Automation trades this portfolio and manages its own exits. This check is meant for stocks you keep yourself.</p>
    <p v-if="IS_LIVE && accounts && !accounts.length" role="status">No LIVE account yet. Add one on the Accounts page.</p>
    <p v-if="problem" role="alert">{{ problem }} <button v-if="IS_LIVE && !accounts" type="button" @click="loadAccounts">Retry</button></p>
    <p v-if="checking" role="status">Reading a year of prices and asking for the explanation. This can take up to a minute.</p>
    <p v-if="result?.message" role="status" data-testid="holdings-message">{{ result.message }}</p>

    <template v-if="totals">
      <dl class="holdings-totals" data-testid="holdings-totals">
        <div><dt>Account value</dt><dd>{{ money(totals.value) }}</dd></div>
        <div><dt>Gain since purchase</dt><dd :class="tone(totals.gain?.percent)">{{ gainText(totals.gain) || '—' }}</dd></div>
        <div><dt>Cash</dt><dd>{{ share(totals.cash_pct) }}</dd></div>
        <div><dt>Largest position</dt><dd>{{ share(totals.largest_pct) }}</dd></div>
        <div title="The account is as concentrated as this many positions of equal size"><dt>Spread like</dt><dd>{{ totals.equal_positions ? `${totals.equal_positions} equal positions` : '—' }}</dd></div>
      </dl>
      <p class="holdings-counts"><span v-for="item in counts" :key="item.id" class="status-chip" :data-tone="item.tone">{{ item.count }} · {{ item.label }}</span></p>
      <div v-if="result.summary" class="holdings-summary" data-testid="holdings-summary"><h3>Explanation <small>written by OpenAI ({{ result.ai.model }}) from rounded percentages only</small></h3><p>{{ result.summary }}</p></div>
      <p v-else-if="aiProblem(result.ai.error)" data-testid="holdings-ai-problem">{{ aiProblem(result.ai.error) }}</p>
      <p v-if="!attention && counts.some(item => item.id === 'ok')">Nothing here needs a closer look by these rules.</p>

      <div class="table-scroll">
        <table data-testid="holdings-table">
          <thead><tr><th scope="col">Holding</th><th scope="col">Result</th><th scope="col">Of account</th><th scope="col">Since purchase</th>
            <th scope="col">3 months</th><th scope="col">1 year</th><th scope="col" title="Percentage points against the S&P 500 over one year">vs S&amp;P 500</th></tr></thead>
          <tbody v-for="row in rows" :key="row.kind + row.symbol" :data-holding="row.symbol" :data-status="row.status">
            <tr>
              <th scope="row">{{ row.name }}</th>
              <td><span class="status-chip" :data-tone="row.state.tone">{{ row.state.label }}</span></td>
              <td>{{ share(row.weight) }}</td><td :class="tone(row.gain)">{{ whole(row.gain) }}</td>
              <td :class="tone(row.facts?.return_3m_pct)">{{ whole(row.facts?.return_3m_pct) }}</td>
              <td :class="tone(row.facts?.return_1y_pct)">{{ whole(row.facts?.return_1y_pct) }}</td>
              <td :class="tone(row.facts?.relative_1y_pct)">{{ whole(row.facts?.relative_1y_pct).replace('%', ' pts') }}</td>
            </tr>
            <tr class="why"><td colspan="7"><div>
              <p>{{ row.reasons.join(' ') }}<template v-if="row.note"><br><span class="ai-note">{{ row.note }}</span></template></p>
              <button v-if="row.kind === 'stock'" type="button" class="quiet" :aria-label="'Full analysis of ' + row.symbol" @click="emit('analyze', row.symbol)">Full analysis</button>
            </div></td></tr>
          </tbody>
        </table>
      </div>
      <p class="holdings-notes"><template v-for="note in result.notes" :key="note">{{ note + ' ' }}</template>
        Fixed rules set every result. The AI only explains it and cannot change it.</p>
    </template>
  </section>
</template>

<style scoped>
.holdings-check { font-variant-numeric:tabular-nums; }
h2 { margin:0 0 6px; }
.holdings-about { margin:0; max-width:95ch; font-size:13px; line-height:1.5; }
.holdings-automated { margin:0 0 12px; padding:8px 12px; border-left:3px solid #b45309; background:rgb(180 83 9 / 8%); font-size:13px; }
.holdings-pick { display:flex; flex-wrap:wrap; align-items:end; gap:10px 14px; margin:14px 0; }
.holdings-pick label { display:grid; gap:5px; font-size:13px; }
.holdings-pick select { min-height:39px; }
.holdings-pick .pf-switch { flex:0 1 430px; }
.holdings-totals { display:grid; grid-template-columns:repeat(auto-fit, minmax(135px, 1fr)); gap:10px 18px; margin:16px 0 10px; }
.holdings-totals dt { font-size:12px; text-transform:none; opacity:.75; }
.holdings-totals dd { margin:2px 0 0; font-size:17px; overflow-wrap:anywhere; }
.holdings-counts { display:flex; flex-wrap:wrap; gap:6px; margin:10px 0; }
.status-chip { display:inline-block; padding:2px 8px; border:1px solid currentColor; border-radius:5px; font-size:12px; font-weight:600; white-space:nowrap; }
.status-chip[data-tone=good], .gain { color:#087247; }
.status-chip[data-tone=warn] { color:#8a5300; }
.status-chip[data-tone=bad], .loss { color:#ab3434; }
.holdings-summary { margin:14px 0; padding:12px 14px; border-left:3px solid #257de0; background:rgb(37 125 224 / 7%); }
.holdings-summary h3 { margin:0 0 4px; font-size:14px; }
.holdings-summary h3 small { font-weight:400; }
.holdings-summary p { margin:0; line-height:1.5; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th, td { padding:8px 8px 2px; text-align:right; white-space:nowrap; }
thead th { padding-bottom:6px; }
:is(th, td):first-child, tr:not(.why) > :nth-child(2) { text-align:left; }
th[scope=row] { white-space:normal; font-size:14px; }
tbody { border-top:1px solid rgb(128 128 128 / 30%); }
#app .holdings-check tbody tr :is(th, td) { border:0; }
.why td { padding:0 8px 9px; text-align:left; white-space:normal; }
.why div { display:flex; align-items:start; justify-content:space-between; gap:8px 16px; }
.why p { margin:0; max-width:100ch; line-height:1.45; }
.why button { flex:none; padding:3px 9px; font-size:12px; }
.ai-note { opacity:.8; font-style:italic; }
.holdings-notes { margin:12px 0 0; font-size:12px; }
@media (max-width:650px) {
  .why div { flex-direction:column; }
  th, td, .why td { padding-inline:5px; }
  /* Wide system fonts need more room than the screen has. */
  thead th, tr:not(.why) .status-chip { white-space:normal; }
  /* Three figures less, or the reasons would scroll sideways with the table. The reasons say them. */
  tr:not(.why) > :nth-child(n+5), thead th:nth-child(n+5) { display:none; }
}
:global([data-theme=dark] #app .holdings-check .gain), :global([data-theme=dark] #app .holdings-check .status-chip[data-tone=good]) { color:#4ade80; }
:global([data-theme=dark] #app .holdings-check .loss), :global([data-theme=dark] #app .holdings-check .status-chip[data-tone=bad]) { color:#f87171; }
:global([data-theme=dark] #app .holdings-check .status-chip[data-tone=warn]) { color:#fbbf24; }
</style>
