<script setup>
import { computed, ref } from 'vue'
import Scorecard from './Scorecard.vue'
import {
  formatTimestamp,
  getHorizon,
  normalizeHorizon,
} from '../horizons'
import {
  aiCallsText, candidateBadge, formatActiveSet, formatSignalParams, proposalVerdict, selectionProviderText, selectionSourceLabel,
  untestedSymbols,
} from '../automationOptions'

// Prompt 78 E: strategies are chosen per ticker by the backend (scorecards, then an AI check and pick). This panel
// shows that choice, every candidate's check result and the walk-forward scorecards. The only owner input is
// confirming a proposed failing or untested strategy, plus "Re-check now" / "Check with AI".
const props = defineProps({
  horizon: { type: String, default: 'intraday' },
  symbol: { type: String, default: '' },
  recommendations: { type: Object, default: null },
  loading: Boolean,
  refreshing: Boolean,
  refreshProgress: { type: Object, default: null },
  refreshError: { type: String, default: '' },
  disabled: Boolean,
  selections: { type: Array, default: () => [] },
  selectionLoading: Boolean,
  selectionError: { type: String, default: '' },
  callsPerHour: { type: Object, default: null },
  live: Boolean,
  paused: Boolean,
  aiPreview: Boolean,
  aiReview: { type: Boolean, default: true },
  checking: Boolean,
})

const emit = defineEmits(['refresh', 'refresh-symbols', 'fetch-symbols', 'preview-ai', 'recheck', 'confirm'])

const isAutoHorizon = computed(() => String(props.horizon || '').toLowerCase() === 'auto')
const horizonInfo = computed(() => isAutoHorizon.value
  ? { id: 'auto', label: 'All Horizons (Auto)', description: 'Evaluates scalp, intraday, and swing setups per ticker.' }
  : getHorizon(normalizeHorizon(props.horizon)))
function horizonTag(selection) {
  if (!selection?.horizon) return ''
  const label = { scalp: 'Scalp', intraday: 'Intraday', swing: 'Swing' }[selection.horizon] || selection.horizon
  return selection.interval ? `${label} · ${selection.interval}` : label
}
const expandedCards = ref(new Set())
const openCandidates = ref(new Set())
const showAllSelections = ref(false)
const COLLAPSED_SELECTION_LIMIT = 8
const visibleSelections = computed(() =>
  showAllSelections.value || props.selections.length <= COLLAPSED_SELECTION_LIMIT
    ? props.selections
    : props.selections.slice(0, COLLAPSED_SELECTION_LIMIT),
)

// Templates auto-unwrap refs, so the template passes a name rather than the ref itself.
const toggleSets = { cards: expandedCards, candidates: openCandidates }
function toggle(which, id) {
  const target = toggleSets[which]
  const next = new Set(target.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  target.value = next
}

const available = computed(() => Boolean(props.recommendations?.available))
const passingItems = computed(() => available.value ? (props.recommendations.items ?? []) : [])
const failingItems = computed(() => available.value ? (props.recommendations.failing ?? []) : [])
const nonePass = computed(() => available.value && (props.recommendations.nonePass || passingItems.value.length === 0))
const primarySelection = computed(() => props.selections.find(s => s.symbol === props.symbol.toUpperCase()) ?? null)
const untested = computed(() => untestedSymbols(props.selections))
const refreshProgressLabel = computed(() => {
  if (!props.refreshing) return ''
  const p = props.refreshProgress
  if (p && Number.isFinite(Number(p.total)) && Number(p.total) > 0) {
    const cur = p.current ? ` · ${String(p.current).replace('|', ' ')}` : ''
    return `Refreshing ${p.done ?? 0}/${p.total}${cur}…`
  }
  return 'Refreshing…'
})
const callsText = computed(() => aiCallsText(props.callsPerHour, { tickers: props.selections.length, aiReview: props.aiReview }))

function itemBadge(item) {
  const name = String(item.strategy || '').toLowerCase().replace('_cross', '')
  const candidate = primarySelection.value?.candidates.find(c => c.strategy.toLowerCase() === name)
  return candidate ? candidateBadge(candidate, primarySelection.value) : ''
}
function badgeClass(label) {
  return { Active: 'is-active', Shortlisted: 'is-short', 'Awaiting confirmation': 'is-await' }[label] ?? ''
}
function statusClass(selection) {
  if (selection.status === 'awaiting_confirmation') return 'is-await'
  return selection.source === 'deterministic' ? 'is-det' : 'is-active'
}
function money(value) {
  return value == null ? '—' : value.toLocaleString('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' })
}
function proposalText(selection) {
  const { verdict, reasons } = proposalVerdict(selection)
  const what = { Untested: 'untested (no scorecard)', Fail: 'FAILED the pass bar' }[verdict] ?? 'passes the base bar only'
  return reasons.length ? `${what}: ${reasons.join(verdict === 'Fail' ? ', ' : ' ')}` : what
}
function confirm(selection) {
  const member = selection.proposal[0]
  if (!member) return
  const what = member.untested ? 'has no walk-forward scorecard (untested)'
    : member.passed ? 'passes the base bar only' : 'did not pass the validation bar'
  if (!window.confirm(`${member.label} on ${selection.symbol} ${what}. Activate it for this paper run anyway?`)) return
  emit('confirm', { symbol: selection.symbol, strategy: member.strategy })
}
</script>

<template>
  <section class="recommendations-box" data-testid="recommendations-panel" aria-labelledby="recommendations-heading">
    <div class="recommendations-head">
      <div>
        <h3 id="recommendations-heading">
          Recommended · selected strategies · {{ horizonInfo.label }}
          <span class="sel-mode" :class="live && !paused ? 'is-live' : ''" data-testid="selection-mode">{{ paused ? 'PAUSED' : live ? 'LIVE RUN' : 'PREVIEW' }}</span>
        </h3>
        <div class="rec-meta">
          <span v-if="!live">{{ aiPreview ? 'AI check preview (cached 20 min, reused at start)' : 'Python preview from stored scorecards. The AI check runs when the run starts.' }}</span>
          <span v-else-if="!paused">Re-checked automatically every {{ callsPerHour?.recheckMinutes ?? 30 }} min.</span>
        </div>
      </div>
      <div class="sel-actions">
        <button v-if="live && !paused" type="button" class="quiet" :disabled="checking" data-testid="selection-recheck" @click="emit('recheck')">
          {{ checking ? 'Re-check queued…' : 'Re-check now' }}</button>
        <button v-else-if="!paused" type="button" class="quiet" :disabled="disabled || checking || !selections.length" data-testid="selection-preview-ai"
                title="Runs the AI check and pick now for every ticker (paid model calls)" @click="emit('preview-ai')">
          {{ checking ? 'Checking with AI…' : 'Check with AI' }}</button>
        <button v-if="available" type="button" class="quiet" :disabled="disabled || loading || refreshing"
                data-testid="recommendations-refresh" @click="emit('refresh')">{{ refreshing ? refreshProgressLabel : 'Refresh scorecards' }}</button>
      </div>
    </div>
    <p v-if="!paused" class="sel-calls" data-testid="selection-calls">{{ callsText }}</p>
    <p v-if="selectionError" class="rec-error" role="alert">{{ selectionError }}</p>
    <p v-if="refreshError" class="rec-error" role="alert">{{ refreshError }}</p>
    <p v-if="selectionLoading && !selections.length" class="rec-calm" data-testid="selection-loading">Selecting strategies…</p>

    <div v-if="untested.length" class="sel-untested" data-testid="selection-untested">
      <span>No walk-forward scorecards for <strong>{{ untested.join(', ') }}</strong>. Unconfirmed tickers without scorecards stay watch-only until you confirm a proposal or scorecards exist.</span>
      <div class="sel-untested-actions">
        <button v-if="!paused" type="button" class="quiet" :disabled="refreshing" data-testid="refresh-untested" @click="emit('refresh-symbols', untested)">
          {{ refreshing ? refreshProgressLabel : 'Evaluate cached history' }}</button>
        <button v-if="!paused" type="button" class="quiet" :disabled="refreshing" data-testid="fetch-untested"
                title="Downloads Schwab historical bars and runs walk-forward sweeps for these tickers"
                @click="emit('fetch-symbols', untested)">
          {{ refreshing ? 'Working…' : 'Fetch Schwab history &amp; score' }}</button>
      </div>
    </div>

    <table v-if="selections.length" class="sel-table" aria-label="Selected strategies per ticker">
      <colgroup><col class="sel-col-sym"><col><col class="sel-col-source"><col class="sel-col-time"></colgroup>
      <thead><tr><th scope="col">Ticker</th><th scope="col">Active strategies</th><th scope="col">Source</th><th scope="col">Chosen</th></tr></thead>
      <tbody v-for="s in visibleSelections" :key="s.symbol" data-testid="selection-row" :data-symbol="s.symbol">
        <tr class="sel-main">
          <th scope="row" class="sel-sym">
            <div>{{ s.symbol }}</div>
            <div class="sel-sym-tags">
              <span v-if="s.inPosition" class="sel-tag is-pos" title="Open position — highest priority">In pos</span>
              <span v-if="horizonTag(s)" class="sel-tag is-hz" data-testid="selection-horizon-tag">{{ horizonTag(s) }}</span>
              <span v-if="s.focus === 'high'" class="sel-tag is-high" title="High owner focus">★ High</span>
              <span v-else-if="s.focus === 'low'" class="sel-tag is-low" title="Reduced owner focus">Low</span>
            </div>
          </th>
          <td>
            <strong v-if="s.active.length" data-testid="selection-active">{{ formatActiveSet(s.active) }}</strong>
            <span v-else class="sel-watch">Watch-only</span>
            <div v-if="s.status === 'awaiting_confirmation' && s.proposal.length" class="sel-proposal" data-testid="selection-proposal">
              <span aria-hidden="true">⚠</span> Proposed {{ s.proposal[0].label }} ·
              {{ proposalText(s) }}
              <button v-if="live && !paused" type="button" class="sel-confirm" :data-testid="`selection-confirm-${s.symbol}`" @click="confirm(s)">Confirm…</button>
            </div>
          </td>
          <td><span class="sel-badge" :class="statusClass(s)" data-testid="selection-source">{{ selectionSourceLabel(s) }}</span></td>
          <td class="sel-time"><time :datetime="s.since">{{ formatTimestamp(s.since) }}</time>
            <small>{{ selectionProviderText(s) }}</small></td>
        </tr>
        <tr class="sel-detail">
          <td colspan="4">
            <p class="sel-why" data-testid="selection-rationale">{{ s.rationale || 'No rationale recorded.' }}
              <template v-if="s.regime"> · Regime {{ s.regime }}</template><template v-if="s.catalyst"> · Catalyst {{ s.catalyst }}</template>
              <template v-if="s.error"> · {{ s.error }}</template></p>
            <button type="button" class="quiet sel-expand" :aria-expanded="openCandidates.has(s.symbol)" @click="toggle('candidates', s.symbol)">
              {{ openCandidates.has(s.symbol) ? 'Hide' : 'Show' }} {{ s.candidates.length }} candidate checks</button>
            <div v-if="openCandidates.has(s.symbol)" class="table-scroll sel-candidates-scroll">
              <table class="sel-candidates" :aria-label="`Candidate checks for ${s.symbol}`">
                <thead><tr><th scope="col">Strategy</th><th scope="col"></th><th scope="col" class="num">Fit</th><th scope="col">Check</th>
                  <th scope="col" class="num">Trades</th><th scope="col" class="num">Net after tax</th><th scope="col" class="num">PF</th><th scope="col" class="num">Max DD</th><th scope="col" class="num">Folds +</th></tr></thead>
                <tbody>
                  <tr v-for="c in s.candidates" :key="c.strategy" :class="{ failing: c.passed === false }">
                    <td>{{ c.label }}<small v-if="formatSignalParams(c.strategy, c.params)"> · {{ formatSignalParams(c.strategy, c.params) }}</small></td>
                    <td><span v-if="candidateBadge(c, s)" class="sel-badge" :class="badgeClass(candidateBadge(c, s))">{{ candidateBadge(c, s) }}</span>
                      <span v-else-if="c.passed === false" class="sel-badge is-fail">Failed bar</span>
                      <span v-else-if="c.passed == null" class="sel-badge">Untested</span>
                      <span v-else-if="c.eligible === false" class="sel-badge is-det" :title="(c.scorecard?.evidenceReasons ?? []).join(' ')">Base bar only</span></td>
                    <td class="num">{{ c.fit == null ? '—' : c.fit.toFixed(2) }}</td>
                    <td>{{ c.reason || '—' }}</td>
                    <td class="num">{{ c.scorecard?.trades ?? '—' }}</td>
                    <td class="num" :class="{ 'positive-change': c.scorecard?.netAfterTax > 0, 'negative-change': c.scorecard?.netAfterTax < 0 }">{{ money(c.scorecard?.netAfterTax) }}</td>
                    <td class="num">{{ c.scorecard?.profitFactor ?? '—' }}</td>
                    <td class="num">{{ c.scorecard?.maxDrawdownPct == null ? '—' : c.scorecard.maxDrawdownPct + '%' }}</td>
                    <td class="num">{{ c.scorecard ? `${c.scorecard.foldsPositive}/${c.scorecard.foldsTotal}` : '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-if="selections.length > COLLAPSED_SELECTION_LIMIT" class="sel-more-bar">
      <button type="button" class="quiet" data-testid="selection-toggle-all" @click="showAllSelections = !showAllSelections">
        {{ showAllSelections ? `Show top ${COLLAPSED_SELECTION_LIMIT} priority tickers` : `Show all ${selections.length} tickers` }}
      </button>
    </div>

    <h4 class="sel-subhead">Walk-forward scorecards<span v-if="symbol" class="rec-symbol">{{ symbol.toUpperCase() }}</span>
      <small v-if="available">Generated {{ formatTimestamp(recommendations.generatedAt) }}</small>
      <span v-if="available && recommendations.stale" class="rec-stale" data-testid="recommendations-stale"><span aria-hidden="true">⚠</span> Stale — refresh to re-evaluate</span></h4>

    <p v-if="loading && !available" class="rec-calm" data-testid="recommendations-loading">
      Checking strategy recommendations…
    </p>

    <p v-else-if="!available" class="rec-calm" data-testid="recommendations-unavailable">
      {{ recommendations?.unavailableReason || 'Recommendations are not available yet.' }}
    </p>

    <template v-else>
      <div v-if="nonePass" class="rec-none-pass" data-testid="recommendations-none-pass">
        <strong><span aria-hidden="true">ⓘ</span> No strategy passes the bar for this horizon</strong>
        <p>No candidate met every pass-bar check for {{ horizonInfo.label }}{{ symbol ? ` on ${symbol.toUpperCase()}` : '' }}. That ticker stays watch-only unless you confirm its proposed strategy.</p>
      </div>

      <ol v-else class="rec-list" aria-label="Passing strategy recommendations">
        <li v-for="(item, idx) in passingItems" :key="item.id" class="rec-item" data-testid="recommendation-item">
          <div class="rec-item-bar">
            <span class="rec-rank">#{{ idx + 1 }}</span>
            <span v-if="itemBadge(item)" class="sel-badge" :class="badgeClass(itemBadge(item))" :data-testid="`recommendation-badge-${idx}`">{{ itemBadge(item) }}</span>
            <button type="button" class="quiet" :aria-expanded="expandedCards.has(item.id)" @click="toggle('cards', item.id)">
              {{ expandedCards.has(item.id) ? 'Compact scorecard' : 'Full scorecard' }}
            </button>
          </div>
          <p v-if="formatSignalParams(item.strategy, item.params)" class="rec-params"
             :data-testid="`recommendation-params-${idx}`">
            Signal params: {{ formatSignalParams(item.strategy, item.params) }}
          </p>
          <Scorecard :scorecard="item.scorecard" :compact="!expandedCards.has(item.id)" />
        </li>
      </ol>

      <details v-if="failingItems.length" class="rec-failing" data-testid="recommendations-failing">
        <summary>
          <span>Failing candidates (not recommended)</span>
          <small>{{ failingItems.length }} failed</small>
        </summary>
        <p class="rec-failing-note">
          These candidates did not pass the validation bar. One can only run after you confirm it as a ticker's proposal.
        </p>
        <ul class="rec-list">
          <li v-for="(item, idx) in failingItems" :key="item.id" class="rec-item" data-testid="failing-recommendation-item">
            <div v-if="itemBadge(item)" class="rec-item-bar"><span class="sel-badge" :class="badgeClass(itemBadge(item))" :data-testid="`failing-badge-${idx}`">{{ itemBadge(item) }}</span></div>
            <Scorecard :scorecard="item.scorecard" compact />
          </li>
        </ul>
      </details>
    </template>
  </section>
</template>

<style scoped>
.sel-mode { font: 600 10px/1 var(--term-mono); letter-spacing: .06em; padding: 3px 6px; border: 1px solid var(--term-border-strong); border-radius: var(--term-radius); color: var(--term-text-muted); }
.sel-mode.is-live { color: var(--term-buy); border-color: var(--term-buy); }
.sel-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.sel-calls { margin: 2px 0 8px; font-size: 12px; color: var(--term-text-muted); }
.sel-untested { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; margin: 6px 0 10px; padding: 7px 9px; font-size: 12px;
  border: 1px solid var(--term-warn-border); border-radius: var(--term-radius); background: var(--term-warn-soft); color: var(--term-text); }
.sel-table { width: 100%; border-collapse: collapse; font-size: 12.5px; color: var(--term-text); background: var(--term-surface);
  border: 1px solid var(--term-border); border-radius: var(--term-radius); }
.sel-more-bar { margin-top: 6px; display: flex; justify-content: flex-end; }
.sel-table { table-layout: fixed; }
.sel-col-sym { width: 118px; }
.sel-untested-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.sel-sym-tags { display: flex; flex-wrap: wrap; gap: 3px; margin-top: 3px; }
.sel-tag { font: 600 9.5px/1.25 var(--term-mono); padding: 1px 5px; border-radius: 3px; border: 1px solid var(--term-border-strong); color: var(--term-text-muted); white-space: nowrap; }
.sel-tag.is-pos { color: var(--term-buy); border-color: var(--term-buy); background: var(--term-buy-soft); }
.sel-tag.is-hz { color: var(--term-accent); border-color: var(--term-accent); }
.sel-tag.is-high { color: #9a6b00; border-color: #d4a12a88; background: #d4a12a1c; }
[data-theme=dark] .sel-tag.is-high { color: #f6c959; }
.sel-tag.is-low { opacity: 0.7; }
.sel-col-source { width: 168px; }
.sel-col-time { width: 150px; }
.sel-table { white-space: normal; }
.sel-table td, .sel-table th { overflow-wrap: anywhere; }
.sel-candidates { white-space: nowrap; }
.sel-candidates td:nth-child(4) { white-space: normal; min-width: 160px; }
.sel-candidates-scroll { max-width: 100%; }
.sel-candidates { min-width: 720px; }
@media (max-width: 640px) {
  .sel-table colgroup, .sel-table thead { display: none; }
  .sel-table, .sel-table tbody, .sel-table tr, .sel-table td, .sel-table th { display: block; width: auto; }
  .sel-table .sel-main { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 10px; padding: 6px 8px 0; }
  .sel-table .sel-main > * { border-bottom: 0; padding: 0; }
  .sel-table .sel-main > td:nth-child(2) { flex: 1 1 60%; }
  .sel-table .sel-main > td:nth-child(n+3) { flex: 0 1 auto; }
  .sel-table .sel-candidates { display: table; }
  .sel-table .sel-candidates thead { display: table-header-group; }
  .sel-table .sel-candidates tbody { display: table-row-group; }
  .sel-table .sel-candidates tr { display: table-row; }
  .sel-table .sel-candidates td, .sel-table .sel-candidates th { display: table-cell; }
}
.sel-table th, .sel-table td { padding: 5px 8px; text-align: left; vertical-align: top; border-bottom: 1px solid var(--term-border); }
.sel-table thead th { font: 600 10.5px/1.2 var(--term-mono); text-transform: uppercase; letter-spacing: .04em; color: var(--term-text-dim); background: var(--term-surface-alt); }
.sel-sym { font: 700 13px var(--term-mono); }
.sel-detail td { padding-top: 0; background: var(--term-surface); }
.sel-time small { display: block; color: var(--term-text-dim); font-size: 11px; }
.sel-time time { font-family: var(--term-mono); font-variant-numeric: tabular-nums; }
.sel-watch { color: var(--term-text-muted); font-weight: 600; }
.sel-why { margin: 0 0 4px; color: var(--term-text-muted); font-size: 12px; }
.sel-expand { font-size: 11.5px; padding: 2px 6px; }
.sel-proposal { margin-top: 4px; padding: 4px 6px; font-size: 12px; font-weight: 600; color: var(--term-neg); background: var(--term-sell-soft);
  border-left: 3px solid var(--term-sell); border-radius: var(--term-radius); }
.sel-confirm { margin-left: 6px; padding: 2px 8px; font-size: 11.5px; border: 1px solid var(--term-sell); color: var(--term-sell); background: var(--term-surface); border-radius: var(--term-radius); }
.sel-badge { display: inline-block; padding: 1px 6px; font: 600 10.5px/1.5 var(--term-mono); border: 1px solid var(--term-border-strong);
  border-radius: var(--term-radius); color: var(--term-text-muted); white-space: nowrap; }
.sel-badge.is-active { color: var(--term-buy); border-color: var(--term-buy); background: var(--term-buy-soft); }
.sel-badge.is-short { color: var(--term-accent); border-color: var(--term-accent); background: var(--term-accent-soft); }
.sel-badge.is-await, .sel-badge.is-fail { color: var(--term-neg); border-color: var(--term-sell); background: var(--term-sell-soft); }
.sel-badge.is-det { color: var(--term-warn); border-color: var(--term-warn-border); background: var(--term-warn-soft); }
.sel-candidates { width: 100%; border-collapse: collapse; font-size: 11.5px; margin-top: 4px; }
.sel-candidates th, .sel-candidates td { padding: 3px 6px; border-bottom: 1px solid var(--term-border); text-align: left; }
.sel-candidates .num { text-align: right; font-family: var(--term-mono); font-variant-numeric: tabular-nums; }
.sel-candidates tr.failing td:first-child { color: var(--term-text-muted); }
.sel-subhead { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 14px 0 4px; font-size: 13px; }
.sel-subhead small { font-weight: 400; color: var(--term-text-dim); font-size: 12px; }
.rec-params { margin: 4px 0 6px; font-size: 13px; opacity: 0.85; }
.recommendations-box {
  margin: 14px 0;
  padding: 12px 14px;
  border: 1px solid #dfe6df;
  border-radius: 8px;
  background: #fafbf9;
}
.recommendations-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.recommendations-head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rec-symbol {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 4px;
  border: 1px solid #cfdcd3;
  background: #ffffff;
  color: #284c3f;
}
.rec-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-top: 4px;
  font-size: 12px;
  color: #6a7b70;
}
.rec-stale {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid #e6c67c;
  border-radius: 4px;
  background: #fffbeb;
  color: #854d0e;
  font-weight: 600;
}
.rec-calm {
  margin: 4px 0 0;
  font-size: 13px;
  color: #536a5e;
}
.rec-error {
  margin: 6px 0;
  font-size: 13px;
  color: #b91c1c;
}
.rec-none-pass {
  padding: 10px 12px;
  border: 1px solid #d5e2d7;
  border-left: 4px solid #64748b;
  border-radius: 6px;
  background: #ffffff;
  font-size: 13px;
}
.rec-none-pass strong {
  display: flex;
  align-items: center;
  gap: 6px;
}
.rec-none-pass p {
  margin: 5px 0 0;
  color: #536a5e;
}
.rec-list {
  list-style: none;
  margin: 10px 0 0;
  padding: 0;
  display: grid;
  gap: 12px;
}
.rec-item {
  display: grid;
  gap: 6px;
}
.rec-item-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rec-rank {
  font-size: 12px;
  font-weight: 700;
  color: #536a5e;
  font-variant-numeric: tabular-nums;
}
.rec-failing {
  margin-top: 12px;
  padding: 8px 10px;
  border: 1px solid #dfe6df;
  border-radius: 6px;
  background: #ffffff;
}
.rec-failing summary {
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}
.rec-failing-note {
  margin: 8px 0 4px;
  font-size: 12px;
  color: #536a5e;
}
</style>
