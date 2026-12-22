<script setup>
import { computed, ref } from 'vue'
import StockIcon from './StockIcon.vue'
import { requestJson } from '../api'
import {
  DEFAULT_UNIVERSE_CATALOG,
  FOCUS_LABELS,
  applyPreset,
  catalogIndex,
  cycleFocus,
  includeTickers,
  normalizeTicker,
  resolveUniverseState,
  setTickerFocus,
  toggleExclude,
} from '../universe'

const props = defineProps({
  modelValue: { type: Object, required: true },
  catalog: { type: Object, default: () => DEFAULT_UNIVERSE_CATALOG },
  heldSymbols: { type: Array, default: () => [] },
  holdingsMap: { type: Map, default: () => new Map() },
  watchlists: { type: Array, default: () => [] },
  scorecardCoverage: { type: Object, default: () => ({}) },
  disabled: Boolean,
})

const emit = defineEmits(['update:modelValue'])

const query = ref('')
const suggestions = ref([])
const searching = ref(false)
const searchError = ref('')
const activeSuggestion = ref(-1)
const showExcluded = ref(false)
let searchTimer = null
let searchSeq = 0

const meta = computed(() => catalogIndex(props.catalog))
const resolved = computed(() => resolveUniverseState(props.modelValue, props.catalog, props.heldSymbols))
const overCap = computed(() => resolved.value.summary.active > props.catalog.max_symbols)

const visibleGroups = computed(() => {
  const preset = resolved.value.preset
  const out = []
  if (preset === 'curated') {
    for (const group of props.catalog.groups) {
      const activeCount = group.tickers.filter(t => resolved.value.activeSet.has(t.symbol)).length
      out.push({
        id: group.id,
        label: group.label,
        badge: group.badge,
        description: group.description,
        activeCount,
        totalCount: group.tickers.length,
        tickers: group.tickers,
        custom: false,
      })
    }
  } else if (preset === 'spy_qqq') {
    const core = ['SPY', 'QQQ'].map(sym => ({
      symbol: sym,
      name: meta.value.get(sym)?.name || sym,
    }))
    out.push({
      id: 'spy_qqq',
      label: 'Core Benchmarks',
      badge: 'SPY & QQQ Only',
      description: 'Monitoring SPY and QQQ only. Switch back to Curated Universe anytime.',
      activeCount: core.filter(t => resolved.value.activeSet.has(t.symbol)).length,
      totalCount: core.length,
      tickers: core,
      custom: false,
    })
  }
  if (resolved.value.customIncluded.length) {
    out.push({
      id: 'custom',
      label: preset === 'custom' ? 'Selected Tickers' : 'Custom Added',
      badge: null,
      description: 'Extra stocks or ETFs included by you (or held in this portfolio).',
      activeCount: resolved.value.customIncluded.length,
      totalCount: resolved.value.customIncluded.length,
      tickers: resolved.value.customIncluded.map(sym => ({
        symbol: sym,
        name: meta.value.get(sym)?.name || 'Custom ticker',
      })),
      custom: true,
    })
  }
  return out
})

function update(next) {
  emit('update:modelValue', next)
}

function choosePreset(presetId) {
  if (props.disabled) return
  update(applyPreset(props.modelValue, presetId, props.catalog, props.heldSymbols))
}

function resetDefaults() {
  if (props.disabled) return
  update(applyPreset({ focus: {} }, 'curated', props.catalog, props.heldSymbols))
}

function onToggleExclude(sym) {
  if (props.disabled) return
  update(toggleExclude(props.modelValue, sym, props.catalog, props.heldSymbols))
}

function onCycleFocus(sym) {
  if (props.disabled) return
  const current = resolved.value.focusMap[sym] || 'normal'
  update(setTickerFocus(props.modelValue, sym, cycleFocus(current), props.catalog))
}

function addSymbols(list) {
  if (props.disabled) return
  update(includeTickers(props.modelValue, list, props.catalog))
}

function addWatchlist(event) {
  const list = props.watchlists.find(l => l.id === event.target.value)
  if (list) addSymbols(list.rows.map(r => r.symbol))
  event.target.value = ''
}

function addHoldings() {
  if (!props.holdingsMap?.size) return
  addSymbols([...props.holdingsMap.keys()])
}

function restoreAllExcluded() {
  if (props.disabled || !resolved.value.excluded.length) return
  addSymbols(resolved.value.excluded)
}

function coverageBadge(sym) {
  const cov = props.scorecardCoverage?.[sym]
  if (!cov) return null
  if (cov.passing > 0) return { cls: 'is-ready', title: `${cov.passing} passing walk-forward scorecard(s) across ${cov.horizons.join(', ')}` }
  if (cov.scored) return { cls: 'is-scored', title: `Scored across ${cov.horizons.join(', ')} (none passing current bar)` }
  return { cls: 'is-unscored', title: 'Not scored yet — run scorecard refresh or confirm to trade' }
}

function onSearchInput() {
  searchError.value = ''
  activeSuggestion.value = -1
  clearTimeout(searchTimer)
  const q = query.value.trim()
  if (!q) {
    suggestions.value = []
    searching.value = false
    return
  }
  searchTimer = setTimeout(async () => {
    const seq = ++searchSeq
    searching.value = true
    try {
      const data = await requestJson('/api/stocks/search?q=' + encodeURIComponent(q))
      if (seq !== searchSeq) return
      const rows = Array.isArray(data?.results) ? data.results : Array.isArray(data) ? data : []
      suggestions.value = rows.slice(0, 6).map(item => ({
        symbol: normalizeTicker(item.symbol || item.ticker),
        name: item.name || item.company || '',
      })).filter(item => item.symbol)
    } catch {
      if (seq === searchSeq) suggestions.value = []
    } finally {
      if (seq === searchSeq) searching.value = false
    }
  }, 180)
}

function pickSuggestion(sym) {
  const clean = normalizeTicker(sym)
  if (!clean) {
    searchError.value = 'Enter a valid ticker symbol (letters, numbers, dot or dash).'
    return
  }
  addSymbols([clean])
  query.value = ''
  suggestions.value = []
  activeSuggestion.value = -1
  searchError.value = ''
}

function submitSearch() {
  if (activeSuggestion.value >= 0 && suggestions.value[activeSuggestion.value]) {
    pickSuggestion(suggestions.value[activeSuggestion.value].symbol)
    return
  }
  const tokens = query.value.toUpperCase().split(/[\s,;]+/).filter(Boolean)
  if (!tokens.length) return
  const valid = tokens.map(normalizeTicker).filter(Boolean)
  if (valid.length === tokens.length) {
    addSymbols(valid)
    query.value = ''
    suggestions.value = []
    searchError.value = ''
  } else if (suggestions.value.length) {
    pickSuggestion(suggestions.value[0].symbol)
  } else {
    searchError.value = 'Pick a stock from the list or type valid ticker symbols (e.g. GLD, PLTR).'
  }
}

function onSearchKeydown(event) {
  if (event.key === 'ArrowDown' && suggestions.value.length) {
    event.preventDefault()
    activeSuggestion.value = (activeSuggestion.value + 1) % suggestions.value.length
  } else if (event.key === 'ArrowUp' && suggestions.value.length) {
    event.preventDefault()
    activeSuggestion.value = activeSuggestion.value <= 0 ? suggestions.value.length - 1 : activeSuggestion.value - 1
  } else if (event.key === 'Enter') {
    event.preventDefault()
    submitSearch()
  } else if (event.key === 'Escape') {
    suggestions.value = []
    activeSuggestion.value = -1
  }
}
</script>

<template>
  <section class="universe-picker" data-testid="universe-picker" aria-labelledby="universe-heading">
    <div class="universe-top">
      <div>
        <h3 id="universe-heading">
          Stock universe
          <span class="universe-count" :class="{ 'is-over': overCap }" data-testid="universe-count">
            {{ resolved.summary.active }} / {{ catalog.max_symbols }}
          </span>
        </h3>
        <p class="universe-sub">
          Open positions always take highest priority. Adjust per-stock AI focus or exclude any ticker with one click.
        </p>
      </div>
      <div class="preset-switch" role="group" aria-label="Universe preset">
        <button
          type="button"
          class="preset-btn"
          :class="{ active: resolved.preset === 'curated' }"
          :aria-pressed="resolved.preset === 'curated'"
          :disabled="disabled"
          data-testid="universe-preset-curated"
          @click="choosePreset('curated')"
        >
          Curated Universe
        </button>
        <button
          type="button"
          class="preset-btn"
          :class="{ active: resolved.preset === 'spy_qqq' }"
          :aria-pressed="resolved.preset === 'spy_qqq'"
          :disabled="disabled"
          data-testid="universe-preset-spy_qqq"
          @click="choosePreset('spy_qqq')"
        >
          SPY &amp; QQQ Only
        </button>
      </div>
    </div>

    <div class="universe-controls">
      <div class="search-wrap">
        <input
          v-model="query"
          type="text"
          class="search-input"
          autocomplete="off"
          placeholder="Include a stock or ETF (e.g. Gold, FCX, COIN)…"
          aria-label="Include stock or ETF"
          data-testid="universe-search-input"
          :disabled="disabled"
          @input="onSearchInput"
          @keydown="onSearchKeydown"
        />
        <button
          type="button"
          class="quiet add-btn"
          :disabled="disabled || !query.trim()"
          data-testid="universe-add-btn"
          @click="submitSearch"
        >
          + Include
        </button>
        <ul v-if="suggestions.length" class="search-menu" role="listbox" aria-label="Matching stocks">
          <li v-for="(item, idx) in suggestions" :key="item.symbol">
            <button
              type="button"
              :class="{ highlighted: idx === activeSuggestion }"
              @mousedown.prevent="pickSuggestion(item.symbol)"
            >
              <strong>{{ item.symbol }}</strong>
              <span>{{ item.name }}</span>
            </button>
          </li>
        </ul>
      </div>
      <div class="utility-actions">
        <select v-if="watchlists.length" aria-label="Add watchlist" :disabled="disabled" @change="addWatchlist">
          <option value="">+ Watchlist</option>
          <option v-for="l in watchlists" :key="l.id" :value="l.id">{{ l.name }}</option>
        </select>
        <button v-if="holdingsMap.size" type="button" class="quiet" :disabled="disabled" @click="addHoldings">
          + Holdings
        </button>
        <button type="button" class="quiet" :disabled="disabled" data-testid="universe-reset" @click="resetDefaults">
          Reset defaults
        </button>
      </div>
    </div>
    <p v-if="searchError" class="universe-alert" role="alert">{{ searchError }}</p>
    <p v-if="overCap" class="universe-alert" role="alert">
      Exclude {{ resolved.summary.active - catalog.max_symbols }} ticker(s) to stay within the {{ catalog.max_symbols }}-ticker run limit.
    </p>

    <div class="group-list">
      <div
        v-for="group in visibleGroups"
        :key="group.id"
        class="group-card"
        :class="{ 'is-priority': group.id === 'precious_metals' }"
        :data-testid="`universe-group-${group.id}`"
      >
        <div class="group-head">
          <div class="group-title">
            <strong>{{ group.label }}</strong>
            <span v-if="group.badge" class="group-badge">{{ group.badge }}</span>
            <small class="group-tally">{{ group.activeCount }}/{{ group.totalCount }} active</small>
          </div>
          <small class="group-desc">{{ group.description }}</small>
        </div>

        <div class="ticker-grid">
          <div
            v-for="item in group.tickers"
            :key="item.symbol"
            class="ticker-chip"
            :class="{
              'is-excluded': resolved.excludedSet.has(item.symbol),
              'is-held': resolved.heldSet.has(item.symbol),
              'is-high': !resolved.excludedSet.has(item.symbol) && resolved.focusMap[item.symbol] === 'high',
              'is-low': !resolved.excludedSet.has(item.symbol) && resolved.focusMap[item.symbol] === 'low',
            }"
            :data-testid="`universe-ticker-${item.symbol}`"
          >
            <div class="chip-main">
              <StockIcon :symbol="item.symbol" />
              <div class="chip-text">
                <div class="chip-sym-row">
                  <span class="chip-sym">{{ item.symbol }}</span>
                  <span
                    v-if="coverageBadge(item.symbol)"
                    class="cov-dot"
                    :class="coverageBadge(item.symbol).cls"
                    :title="coverageBadge(item.symbol).title"
                    aria-hidden="true"
                  />
                  <span
                    v-if="resolved.heldSet.has(item.symbol)"
                    class="held-pill"
                    title="Active open position — strictly highest priority"
                    data-testid="in-position-badge"
                  >
                    In position
                  </span>
                </div>
                <span class="chip-name" :title="item.name">{{ item.name }}</span>
              </div>
            </div>

            <div class="chip-actions">
              <button
                v-if="!resolved.excludedSet.has(item.symbol)"
                type="button"
                class="focus-pill"
                :class="`focus-${resolved.focusMap[item.symbol] || 'normal'}`"
                :disabled="disabled"
                :data-testid="`focus-toggle-${item.symbol}`"
                :title="`AI Focus: ${FOCUS_LABELS[resolved.focusMap[item.symbol] || 'normal']}. Click to cycle High / Normal / Low.`"
                @click="onCycleFocus(item.symbol)"
              >
                <span v-if="resolved.focusMap[item.symbol] === 'high'" aria-hidden="true">★ </span>{{ FOCUS_LABELS[resolved.focusMap[item.symbol] || 'normal'] }}
              </button>
              <button
                type="button"
                class="excl-btn"
                :disabled="disabled || resolved.heldSet.has(item.symbol)"
                :data-testid="`exclude-toggle-${item.symbol}`"
                :aria-label="resolved.excludedSet.has(item.symbol) ? `Include ${item.symbol}` : `Exclude ${item.symbol}`"
                :title="resolved.heldSet.has(item.symbol) ? 'Keep open positions active until exited' : (resolved.excludedSet.has(item.symbol) ? `Re-include ${item.symbol}` : `Exclude ${item.symbol}`)"
                @click="onToggleExclude(item.symbol)"
              >
                {{ resolved.excludedSet.has(item.symbol) ? '+ Include' : '×' }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="universe-footer" data-testid="universe-summary">
      <span>
        <strong>{{ resolved.summary.active }} active</strong>
        <template v-if="resolved.summary.held"> · {{ resolved.summary.held }} in position (top priority)</template>
        · {{ resolved.summary.high }} High focus
        · {{ resolved.summary.normal }} Normal
        <template v-if="resolved.summary.low"> · {{ resolved.summary.low }} Low</template>
        <template v-if="resolved.summary.excluded"> · {{ resolved.summary.excluded }} excluded</template>
      </span>
      <button
        v-if="resolved.summary.excluded"
        type="button"
        class="quiet"
        :disabled="disabled"
        @click="restoreAllExcluded"
      >
        Restore excluded ({{ resolved.summary.excluded }})
      </button>
    </div>
  </section>
</template>

<style scoped>
.universe-picker { display: grid; gap: 12px; }
.universe-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.universe-top h3 { margin: 0; font-size: 15px; display: flex; align-items: center; gap: 8px; }
.universe-count { font: 600 12px/1 var(--term-mono); padding: 3px 7px; border-radius: 4px; border: 1px solid var(--term-border-strong); color: var(--term-text-muted); }
.universe-count.is-over { color: var(--term-neg); border-color: var(--term-sell); background: var(--term-sell-soft); }
.universe-sub { margin: 4px 0 0; font-size: 12.5px; color: var(--term-text-muted); }
.preset-switch { display: inline-flex; border: 1px solid var(--term-border-strong); border-radius: 6px; overflow: hidden; background: var(--term-surface); }
.preset-btn { border: 0; border-radius: 0; padding: 6px 12px; font-size: 12.5px; font-weight: 600; background: transparent; color: var(--term-text-muted); cursor: pointer; }
.preset-btn + .preset-btn { border-left: 1px solid var(--term-border-strong); }
.preset-btn.active { background: var(--term-accent); color: #fff; }
.universe-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.search-wrap { position: relative; display: flex; gap: 6px; flex: 1 1 240px; min-width: 0; }
.search-input { flex: 1 1 auto; min-width: 0; padding: 7px 10px; font: inherit; font-size: 13px; border: 1px solid var(--term-border-strong); border-radius: 6px; background: var(--term-surface); color: var(--term-text); }
.add-btn { white-space: nowrap; }
.search-menu { position: absolute; left: 0; right: 0; top: calc(100% + 4px); z-index: 25; list-style: none; margin: 0; padding: 4px; border: 1px solid var(--term-border-strong); border-radius: 6px; background: var(--term-surface); box-shadow: 0 8px 20px rgba(0,0,0,.14); }
.search-menu button { width: 100%; display: flex; justify-content: space-between; gap: 10px; padding: 6px 8px; border: 0; border-radius: 4px; background: transparent; color: var(--term-text); text-align: left; font-size: 12.5px; cursor: pointer; }
.search-menu button:hover, .search-menu button.highlighted { background: var(--term-accent-soft); }
.search-menu span { color: var(--term-text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.utility-actions { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.utility-actions select { padding: 5px 8px; font-size: 12px; border-radius: 5px; }
.universe-alert { margin: 0; font-size: 12.5px; font-weight: 600; color: var(--term-neg); }
.group-list { display: grid; gap: 10px; }
.group-card { padding: 10px 12px; border: 1px solid var(--term-border); border-radius: 8px; background: var(--term-surface); display: grid; gap: 8px; }
.group-card.is-priority { border-color: #d4a12a99; background: linear-gradient(180deg, #d4a12a12 0%, transparent 100%); }
.group-head { display: grid; gap: 2px; }
.group-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 13px; }
.group-badge { font: 700 10.5px/1.3 var(--term-mono); text-transform: uppercase; letter-spacing: .04em; padding: 2px 7px; border-radius: 999px; background: #d4a12a26; color: #9a6b00; border: 1px solid #d4a12a77; }
[data-theme=dark] .group-badge { color: #f6c959; background: #d4a12a24; border-color: #d4a12a66; }
.group-tally { font-family: var(--term-mono); font-size: 11.5px; color: var(--term-text-dim); margin-left: auto; }
.group-desc { font-size: 11.5px; color: var(--term-text-muted); }
.ticker-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 205px), 1fr)); gap: 7px; }
.ticker-chip { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 6px 8px; border: 1px solid var(--term-border); border-radius: 6px; background: var(--term-surface-alt, transparent); transition: border-color .15s, opacity .15s; min-width: 0; }
.ticker-chip.is-high { border-color: #d4a12a88; }
.ticker-chip.is-held { border-color: var(--term-buy); background: var(--term-buy-soft); }
.ticker-chip.is-low { opacity: 0.78; }
.ticker-chip.is-excluded { opacity: 0.5; border-style: dashed; }
.chip-main { display: flex; align-items: center; gap: 7px; min-width: 0; flex: 1 1 auto; }
.chip-main :deep(.stock-icon) { width: 22px; height: 22px; border-radius: 5px; font-size: 9.5px; flex: none; }
.chip-text { min-width: 0; display: grid; }
.chip-sym-row { display: flex; align-items: center; gap: 5px; }
.chip-sym { font: 700 12.5px/1.2 var(--term-mono); }
.chip-name { font-size: 11px; color: var(--term-text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cov-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; }
.cov-dot.is-ready { background: #1ea874; }
.cov-dot.is-scored { background: #d49b2a; }
.cov-dot.is-unscored { background: var(--term-border-strong); }
.held-pill { font: 700 9.5px/1.2 var(--term-mono); text-transform: uppercase; padding: 1px 5px; border-radius: 3px; color: var(--term-buy); border: 1px solid var(--term-buy); }
.chip-actions { display: inline-flex; align-items: center; gap: 4px; flex: none; }
.focus-pill { font: 600 10.5px/1.2 var(--term-mono); padding: 3px 6px; border-radius: 4px; border: 1px solid var(--term-border-strong); background: transparent; color: var(--term-text-muted); cursor: pointer; white-space: nowrap; }
.focus-pill.focus-high { border-color: #d4a12a99; color: #9a6b00; background: #d4a12a1f; }
[data-theme=dark] .focus-pill.focus-high { color: #f6c959; }
.focus-pill.focus-low { opacity: 0.72; }
.excl-btn { font-size: 12px; font-weight: 700; line-height: 1; padding: 3px 6px; border-radius: 4px; border: 1px solid transparent; background: transparent; color: var(--term-text-muted); cursor: pointer; }
.excl-btn:hover:not(:disabled) { border-color: var(--term-border-strong); color: var(--term-text); }
.excl-btn:disabled { opacity: 0.35; cursor: not-allowed; }
.universe-footer { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px; color: var(--term-text-muted); padding: 6px 2px 0; }
</style>
