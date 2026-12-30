<script setup>
import { computed, ref } from 'vue'
import Scorecard from './Scorecard.vue'
import ExplainButton from './ExplainButton.vue'
import ShowMore from './ShowMore.vue'
import {
  formatTimestamp,
  getHorizon,
  normalizeHorizon,
} from '../horizons'
import {
  aiCallsText, candidateBadge, formatActiveSet, formatSignalParams, pendingConfirmations, proposalDescription,
  proposalVerdict, selectionProviderText, selectionSourceLabel, selectionSummary, untestedSymbols,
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
  confirming: Boolean,
})

const emit = defineEmits(['refresh', 'refresh-symbols', 'fetch-symbols', 'preview-ai', 'recheck', 'confirm', 'confirm-all'])

const isAutoHorizon = computed(() => String(props.horizon || '').toLowerCase() === 'auto')
const horizonInfo = computed(() => isAutoHorizon.value
  ? { id: 'auto', label: 'Auto', description: 'Best-fit horizon per ticker.' }
  : getHorizon(normalizeHorizon(props.horizon)))
function horizonTag(selection) {
  if (!selection?.horizon) return ''
  const label = { scalp: 'Scalp', intraday: 'Intraday', swing: 'Swing' }[selection.horizon] || selection.horizon
  return selection.interval ? `${label} · ${selection.interval}` : label
}
const expandedCards = ref(savedExpansions('cards'))
const openCandidates = ref(savedExpansions('candidates'))
const toggleSets = { cards: expandedCards, candidates: openCandidates }

function savedExpansions(which) {
  try {
    const stored = JSON.parse(localStorage.getItem('bullward-disclosure:recommendations-' + which))
    return new Set(Array.isArray(stored) ? stored : [])
  } catch { return new Set() }
}

function toggle(which, id) {
  const target = toggleSets[which]
  const next = new Set(target.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  target.value = next
  try { localStorage.setItem('bullward-disclosure:recommendations-' + which, JSON.stringify([...next])) } catch {}
}

const unexplained = s => Boolean(!s.active.length && s.rationale && !(s.status === 'awaiting_confirmation' && s.proposal.length))

const detailNotes = s => [
  unexplained(s) ? '' : s.rationale || 'No rationale recorded.',
  s.regime && `Regime ${s.regime}`, s.catalyst && `Catalyst ${s.catalyst}`, selectionProviderText(s),
].filter(Boolean).join(' · ')

const showAllSelections = ref(false)
const COLLAPSED_SELECTION_LIMIT = 8
const prioritySelections = computed(() => props.selections.filter((selection, index) =>
  index < COLLAPSED_SELECTION_LIMIT || selection.error || selection.status === 'awaiting_confirmation',
))
const visibleSelections = computed(() => showAllSelections.value ? props.selections : prioritySelections.value)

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
const summary = computed(() => selectionSummary(props.selections))
const summaryParts = computed(() => {
  const value = summary.value
  if (!value) return []
  const list = pairs => pairs.map(([name, count]) => count > 1 ? `${name} ×${count}` : name).join(', ')
  return [
    // Only a live, unpaused run trades; a preview or paused run says what is ready or selected instead.
    { key: 'tickers', label: 'Tickers', text: `${value.tickers}: ${value.trading} ${props.paused ? 'selected' : props.live ? 'trading' : 'ready'}` +
      (value.awaiting ? `, ${value.awaiting} awaiting confirmation` : '') + (value.watching ? `, ${value.watching} watch-only` : '') },
    value.sources.length && { key: 'sources', label: 'Picked by', text: list(value.sources) },
    value.horizons.length && { key: 'horizons', label: 'Horizon', text: list(value.horizons) },
    value.strategies.length && { key: 'strategies', label: 'Strategies', text: list(value.strategies) },
    value.latest && { key: 'latest', label: 'Last checked', text: formatTimestamp(value.latest) },
  ].filter(Boolean)
})
const awaiting = computed(() => pendingConfirmations(props.selections))
function confirmAll() {
  const items = awaiting.value
  if (!items.length) return
  const lines = items.map(item => `• ${item.symbol}: ${proposalDescription(item)} (${item.verdict === 'Fail' ? 'failed the validation bar'
    : item.verdict === 'Untested' ? 'untested, no scorecard' : 'passes the base bar only'})`)
  if (!window.confirm(`Activate these ${items.length} proposed strategies for this paper run anyway?\n\n${lines.join('\n')}\n\n`
    + 'A proposal that changes before it is confirmed is refused.')) return
  emit('confirm-all', items)
}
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
  const [item] = pendingConfirmations([selection])
  if (!item) return
  const member = selection.proposal[0]
  const what = member.untested ? 'has no walk-forward scorecard (untested)'
    : member.passed ? 'passes the base bar only' : 'did not pass the validation bar'
  if (!window.confirm(`${proposalDescription(item)} on ${selection.symbol} ${what}. Activate it for this paper run anyway?`)) return
  emit('confirm', item)
}
</script>

<template>
  <section class="recommendations-box" data-testid="recommendations-panel" aria-labelledby="recommendations-heading">
    <div class="recommendations-head">
      <div>
        <div class="rec-heading-row">
          <h3 id="recommendations-heading">
            Selected strategies · {{ horizonInfo.label }}
            <span class="sel-mode" :class="live && !paused ? 'is-live' : ''" data-testid="selection-mode">{{ paused ? 'PAUSED' : live ? 'LIVE RUN' : 'PREVIEW' }}</span>
          </h3>
          <ExplainButton term="evidence gate" section="Strategy recommendations" />
        </div>
      </div>
      <div class="sel-actions">
        <button v-if="live && !paused" type="button" class="quiet" :disabled="checking" data-testid="selection-recheck" @click="emit('recheck')">
          {{ checking ? 'Re-check queued…' : 'Re-check now' }}</button>
        <button v-else-if="!paused" type="button" class="quiet" :disabled="disabled || checking || !selections.length" data-testid="selection-preview-ai"
                title="Run the AI check now for every ticker" @click="emit('preview-ai')">
          {{ checking ? 'Checking with AI…' : 'Check with AI' }}</button>
        <button v-if="available" type="button" class="quiet" :disabled="disabled || loading || refreshing"
                data-testid="recommendations-refresh" @click="emit('refresh')">{{ refreshing ? refreshProgressLabel : 'Refresh scorecards' }}</button>
      </div>
    </div>
    <ShowMore v-if="!paused || !live" storage-key="recommendations-review" label="AI review and calls">
        <div class="rec-meta">
          <span v-if="!live">{{ aiPreview ? 'AI check preview (cached 20 min, reused at start)' : 'Preview from stored scorecards. The AI check runs at start.' }}</span>
          <span v-else-if="!paused">Re-checked automatically every {{ callsPerHour?.recheckMinutes ?? 30 }} min.</span>
        </div>
      <p v-if="!paused" class="sel-calls" data-testid="selection-calls">{{ callsText }}</p>
    </ShowMore>
    <dl v-if="summaryParts.length" class="sel-summary" data-testid="selection-summary">
      <div v-for="part in summaryParts" :key="part.key"><dt>{{ part.label }}</dt><dd>{{ part.text }}</dd></div>
    </dl>
    <div v-if="live && !paused && awaiting.length" class="sel-confirm-all" data-testid="selection-confirm-all-bar">
      <span><span aria-hidden="true">⚠</span> {{ awaiting.length }} ticker{{ awaiting.length === 1 ? '' : 's' }} wait{{ awaiting.length === 1 ? 's' : '' }} for your confirmation
        ({{ awaiting.map(item => item.symbol).join(', ') }}); until then {{ awaiting.length === 1 ? 'it is' : 'they are' }} watch-only.</span>
      <button type="button" class="sel-confirm" :disabled="confirming" data-testid="selection-confirm-all" @click="confirmAll">
        {{ confirming ? 'Confirming…' : `Confirm all (${awaiting.length})…` }}</button>
    </div>
    <p v-if="selectionError" class="rec-error" role="alert">{{ selectionError }}</p>
    <p v-if="refreshError" class="rec-error" role="alert">{{ refreshError }}</p>
    <p v-if="selectionLoading && !selections.length" class="rec-calm" data-testid="selection-loading">Selecting strategies…</p>

    <div v-if="untested.length" class="sel-untested" data-testid="selection-untested">
      <span>No scorecards for <strong>{{ untested.join(', ') }}</strong>. Watch-only until confirmed or scored.</span>
      <div class="sel-untested-actions">
        <button v-if="!paused" type="button" class="quiet" :disabled="refreshing" data-testid="refresh-untested" @click="emit('refresh-symbols', untested)">
          {{ refreshing ? refreshProgressLabel : 'Evaluate cached history' }}</button>
        <button v-if="!paused" type="button" class="quiet" :disabled="refreshing" data-testid="fetch-untested"
                title="Download Schwab history and score these tickers"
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
              <ExplainButton v-if="proposalVerdict(s).verdict === 'Passes base bar only'" term="base bar" section="Strategy recommendations" />
              <button v-if="live && !paused" type="button" class="sel-confirm" :disabled="confirming" :data-testid="`selection-confirm-${s.symbol}`" @click="confirm(s)">Confirm…</button>
            </div>
          </td>
          <td><span class="sel-badge" :class="statusClass(s)" data-testid="selection-source">{{ selectionSourceLabel(s) }}</span></td>
          <td class="sel-time"><time :datetime="s.since">{{ formatTimestamp(s.since) }}</time>
          </td>
        </tr>
        <tr class="sel-detail">
          <td colspan="4">
            <p v-if="s.error" class="rec-error" role="alert">{{ s.error }}</p>
            <!-- A watch-only row with no proposal has no other stated reason, so its rationale stays visible. -->
            <p v-if="unexplained(s)" class="sel-why" data-testid="selection-rationale">{{ s.rationale }}</p>
            <button type="button" class="quiet sel-expand" :aria-expanded="openCandidates.has(s.symbol)" @click="toggle('candidates', s.symbol)">
              {{ openCandidates.has(s.symbol) ? 'Show less' : 'Show more' }} · Selection rationale and {{ s.candidates.length }} checks
            </button>
            <div v-if="openCandidates.has(s.symbol)" class="sel-detail-body">
              <p class="sel-why" :data-testid="unexplained(s) ? undefined : 'selection-rationale'">{{ detailNotes(s) }}</p>
              <div v-if="s.candidates.length" class="table-scroll sel-candidates-scroll">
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
            </div>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-if="selections.length > prioritySelections.length" class="sel-more-bar">
      <button type="button" class="quiet" data-testid="selection-toggle-all" @click="showAllSelections = !showAllSelections">
        {{ showAllSelections ? 'Show fewer tickers' : `Show all ${selections.length} tickers` }}
      </button>
    </div>

    <h4 class="sel-subhead">Walk-forward scorecards
      <ExplainButton term="walk-forward scorecards" section="Strategy recommendations" />
      <span v-if="symbol" class="rec-symbol">{{ symbol.toUpperCase() }}</span>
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
        <p>{{ horizonInfo.label }}{{ symbol ? ` · ${symbol.toUpperCase()}` : '' }} stays watch-only unless you confirm a proposal.</p>
      </div>

      <ShowMore v-if="passingItems.length || failingItems.length" storage-key="recommendations-scorecards"
                label="Scorecards" data-testid="recommendations-scorecards-disclosure">
      <ol v-if="!nonePass" class="rec-list" aria-label="Passing strategy recommendations">
        <li v-for="(item, idx) in passingItems" :key="item.id" class="rec-item" data-testid="recommendation-item">
          <div class="rec-item-bar">
            <span class="rec-rank">#{{ idx + 1 }}</span>
            <span v-if="itemBadge(item)" class="sel-badge" :class="badgeClass(itemBadge(item))" :data-testid="`recommendation-badge-${idx}`">{{ itemBadge(item) }}</span>
          </div>
          <button type="button" class="quiet sel-expand" :aria-expanded="expandedCards.has(item.id)" @click="toggle('cards', item.id)">
            {{ expandedCards.has(item.id) ? 'Show less' : 'Show more' }} · Full scorecard
          </button>
          <p v-if="expandedCards.has(item.id) && formatSignalParams(item.strategy, item.params)" class="rec-params"
             :data-testid="`recommendation-params-${idx}`">
            Signal params: {{ formatSignalParams(item.strategy, item.params) }}
          </p>
          <Scorecard :scorecard="item.scorecard" :compact="!expandedCards.has(item.id)" />
        </li>
      </ol>

      <ShowMore v-if="failingItems.length" class="rec-failing" storage-key="recommendations-failing"
                :label="`Failing candidates (not recommended) · ${failingItems.length} failed`" data-testid="recommendations-failing">
        <p class="rec-failing-note">
          Did not pass the pass bar. Runs only if you confirm it.
        </p>
        <ul class="rec-list">
          <li v-for="(item, idx) in failingItems" :key="item.id" class="rec-item" data-testid="failing-recommendation-item">
            <div v-if="itemBadge(item)" class="rec-item-bar"><span class="sel-badge" :class="badgeClass(itemBadge(item))" :data-testid="`failing-badge-${idx}`">{{ itemBadge(item) }}</span></div>
            <Scorecard :scorecard="item.scorecard" compact />
          </li>
        </ul>
      </ShowMore>
      </ShowMore>
    </template>
  </section>
</template>

<style scoped>
.sel-mode { font: 600 10px/1 var(--term-mono); letter-spacing: .06em; padding: 3px 6px; border: 1px solid var(--term-border-strong); border-radius: var(--term-radius); color: var(--term-text-muted); }
.sel-mode.is-live { color: var(--term-accent); border-color: var(--term-accent); }
.sel-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.sel-calls { margin: 2px 0 8px; font-size: 12px; color: var(--term-text-muted); }
.sel-untested { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; margin: 6px 0 10px; padding: 7px 9px; font-size: 12px;
  border: 1px solid var(--term-warn-border); border-radius: var(--term-radius); background: var(--term-warn-soft); color: var(--term-text); }
.sel-table { width: 100%; border-collapse: collapse; font-size: 12.5px; color: var(--term-text); background: var(--term-surface);
  font-variant-numeric:tabular-nums; }
.sel-more-bar { margin-top: 6px; display: flex; justify-content: flex-end; }
.sel-table { table-layout: fixed; }
.sel-col-sym { width: 118px; }
.sel-untested-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.sel-sym-tags { display: flex; flex-wrap: wrap; gap: 3px; margin-top: 3px; }
.sel-tag { font: 600 9.5px/1.25 var(--term-mono); padding: 1px 5px; border-radius: 3px; border: 1px solid var(--term-border-strong); color: var(--term-text-muted); white-space: nowrap; }
.sel-tag.is-pos { font-weight:700; }
.sel-tag.is-hz { color: var(--term-accent); border-color: var(--term-accent); }
.sel-tag.is-high { color: var(--term-warn); border-color: var(--term-warn-border); background: var(--term-warn-soft); }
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
.sel-proposal { margin-top: 4px; padding: 4px 6px; font-size: 12px; font-weight: 600; color: var(--term-neg); background: var(--term-sell-soft);
  border-left: 3px solid var(--term-sell); border-radius: var(--term-radius); }
.sel-summary { display: flex; flex-wrap: wrap; gap: 4px 18px; margin: 4px 0 10px; padding: 7px 10px; border: 1px solid var(--term-border);
  border-radius: var(--term-radius); background: var(--term-surface-alt); font-size: 12px; font-variant-numeric: tabular-nums; }
.sel-summary div { display: flex; gap: 6px; min-width: 0; }
.sel-summary dt { font-size: 10.5px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; color: var(--term-text-muted, #52606d); align-self: center; }
.sel-summary dd { margin: 0; font-weight: 600; }
.sel-confirm-all { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 10px; margin: 0 0 10px; padding: 7px 9px;
  font-size: 12px; border: 1px solid var(--term-sell); border-radius: var(--term-radius); }
.sel-confirm-all .sel-confirm { margin-left: 0; font-weight: 700; }
.sel-confirm:disabled { opacity: .55; cursor: wait; }
.sel-confirm { margin-left: 6px; padding: 2px 8px; font-size: 11.5px; border: 1px solid var(--term-sell); color: var(--term-sell); background: var(--term-surface); border-radius: var(--term-radius); }
.sel-badge { display: inline-block; padding: 1px 6px; font: 600 10.5px/1.5 var(--term-mono); border: 1px solid var(--term-border-strong);
  border-radius: var(--term-radius); color: var(--term-text-muted); white-space: nowrap; }
.sel-badge.is-active { color: var(--term-accent); border-color: var(--term-accent); background: var(--term-accent-soft); }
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
#app .recommendations-box, [data-theme=dark] #app .recommendations-box {
  margin: 12px 0;
  padding-block: 8px;
  border-block: 1px solid var(--term-border);
  background: transparent;
}
.rec-heading-row { display:flex; align-items:center; gap:6px; }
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
  color: var(--term-text-muted);
}
.rec-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-top: 4px;
  font-size: 12px;
  color: var(--term-text-muted);
}
.rec-stale {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid var(--term-warn-border);
  border-radius: 4px;
  background: var(--term-warn-soft);
  color: var(--term-warn);
  font-weight: 600;
}
.rec-calm {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--term-text-muted);
}
#app .rec-error {
  margin: 6px 0;
  font-size: 13px;
  color: var(--term-warn);
}
.rec-none-pass {
  padding: 6px 8px;
  border-inline-start: 3px solid var(--term-warn-border);
  background: var(--term-warn-soft);
  font-size: 13px;
}
.rec-none-pass strong {
  display: flex;
  align-items: center;
  gap: 6px;
}
.rec-none-pass p {
  margin: 5px 0 0;
  color: var(--term-text-muted);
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
#app .sel-expand { width:fit-content; padding:4px 0; border:0; color:var(--term-accent); background:transparent; font-size:.8125rem; font-weight:600; }
.sel-detail-body { padding-block:4px; }
#app .recommendations-box :deep(.scorecard.passed) { border-color:var(--term-border); background:var(--term-surface); }
#app .recommendations-box :deep(.scorecard-header.passed :is(strong, span:not(.scorecard-badge))) { background:transparent; color:inherit; }
#app .recommendations-box :deep(.scorecard-header.passed) { border-color:var(--term-border); background:var(--term-surface-alt); color:var(--term-text); }
#app .recommendations-box :deep(.scorecard-badge.passed) { background:var(--term-accent-soft); color:var(--term-accent-hover); }
#app .recommendations-box :deep(.check-ok .check-mark) { color:var(--term-accent); }
.rec-rank { font-size:12px; font-weight:700; color:var(--term-text-muted); font-variant-numeric:tabular-nums; }
.rec-failing-note {
  margin: 8px 0 4px;
  font-size: 12px;
  color: var(--term-text-muted);
}
</style>
