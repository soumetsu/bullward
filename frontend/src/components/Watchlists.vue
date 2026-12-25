<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson, postJson } from '../api'
import { dayChange, money } from '../portfolioFormatting'
import { accountKind } from '../accounts.js'
import { IS_LIVE } from '../environment'
import { chartHref, routeHref } from '../routes'
import CsvImport from './CsvImport.vue'
import HoldingsImport from './HoldingsImport.vue'
import ShowMore from './ShowMore.vue'
import StockIcon from './StockIcon.vue'
import {
  announceWatchlists,
  buildWatchlistRows,
  chunkSymbols,
  filterAndSortWatchlistRows,
  onWatchlists,
  summarizeWatchlist,
  watchlistSymbolUrl,
  watchlistToCsv,
} from '../watchlists'

const props = defineProps({ profile: Object, portfolios: Array })
const emit = defineEmits(['session-lost'])
const path = '/api/profiles/' + props.profile.id + '/watchlists'

const lists = ref([])
const activeId = ref('')
const draft = ref(null)
const error = ref('')
const busy = ref(false)
const importing = ref(false)
const blocked = ref(false)

// Live quote state (batched via /api/stocks/tape)
const liveQuotes = ref({})
const quotesLoading = ref(false)
const quotesUpdatedAt = ref(null)
const useLivePrices = ref(true)

// Search, filter, sort, and inline quick-add
const filterQuery = ref('')
const filterMode = ref('all')
const sortKey = ref('marketValue')
const sortDir = ref('desc')
const quickQuery = ref('')
const quickSuggestions = ref([])
const quickIndex = ref(-1)
const quickBusy = ref(false)

let quoteTimer = null
let quoteSeq = 0
let searchTimer = null
let searchSeq = 0

const signedUsd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', signDisplay: 'exceptZero' })
const fmtSignedMoney = v => (v == null ? '—' : signedUsd.format(Number(v)))
const fmtPrice = v => (v == null ? '—' : Number(v).toLocaleString('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2 }))
const fmtShares = v => (v == null ? '—' : Number(v).toLocaleString('en-US', { maximumFractionDigits: 4 }))
const fmtPct = v => (v == null ? '—' : dayChange(Number(v)))

const activeList = computed(() => {
  if (!lists.value.length) return null
  return lists.value.find(item => item.id === activeId.value) || lists.value[0]
})

const activeTagPortfolio = computed(() => {
  const tag = activeList.value?.tag
  return tag ? props.portfolios?.find(p => p.id === tag) || null : null
})

const hasSnapshotData = computed(() =>
  Boolean(activeList.value?.rows?.some(r => r.price != null || r.value != null || r.gain != null)),
)

const enrichedRows = computed(() =>
  buildWatchlistRows(activeList.value?.rows ?? [], liveQuotes.value, { useLive: useLivePrices.value }),
)

const summary = computed(() => summarizeWatchlist(enrichedRows.value))

const visibleRows = computed(() =>
  filterAndSortWatchlistRows(enrichedRows.value, {
    query: filterQuery.value,
    filter: filterMode.value,
    sortKey: sortKey.value,
    sortDir: sortDir.value,
  }),
)

const breadthTotal = computed(() => summary.value.gainers + summary.value.losers + summary.value.flat)
const gainersWidth = computed(() => breadthTotal.value ? (summary.value.gainers / breadthTotal.value) * 100 : 0)
const losersWidth = computed(() => breadthTotal.value ? (summary.value.losers / breadthTotal.value) * 100 : 0)

function toggleSort(key) {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc'
  } else {
    sortKey.value = key
    sortDir.value = key === 'symbol' ? 'asc' : 'desc'
  }
}

const sortMark = key => (sortKey.value === key ? (sortDir.value === 'asc' ? ' ↑' : ' ↓') : '')

function edit(item) {
  blocked.value = false
  error.value = ''
  draft.value = {
    id: item?.id,
    name: item?.name || '',
    tag: item?.tag || null,
    text: item?.rows?.map(r => r.symbol).join(', ') || '',
    base: item?.rows?.map(r => r.symbol),       // the server refuses to save over a change made meanwhile in another window
    data: '',
  }
}

async function fetchQuotes(targetList = activeList.value) {
  const symbols = (targetList?.rows ?? []).map(r => r.symbol)
  if (!symbols.length) return
  const seq = ++quoteSeq
  quotesLoading.value = true
  try {
    const chunks = chunkSymbols(symbols)
    const results = await Promise.allSettled(
      chunks.map(chunk => requestJson('/api/stocks/tape?symbols=' + encodeURIComponent(chunk.join(',')))),
    )
    if (seq !== quoteSeq) return
    const next = { ...liveQuotes.value }
    let anyLoaded = false
    for (const res of results) {
      if (res.status !== 'fulfilled' || !Array.isArray(res.value?.items)) continue
      for (const item of res.value.items) {
        if (item?.symbol) {
          next[String(item.symbol).toUpperCase()] = item
          anyLoaded = true
        }
      }
    }
    liveQuotes.value = next
    if (anyLoaded) quotesUpdatedAt.value = new Date()
  } finally {
    if (seq === quoteSeq) quotesLoading.value = false
  }
}

function failed(cause) {
  error.value = cause.message
  if (cause.status === 401) emit('session-lost')
}

async function load() {
  try {
    const prevId = activeId.value
    lists.value = await requestJson(path)
    if (!lists.value.some(item => item.id === activeId.value)) {
      activeId.value = lists.value[0]?.id || ''
    }
    if (activeList.value && activeId.value === prevId) fetchQuotes(activeList.value)
  } catch (e) {
    failed(e)
  }
}

async function save() {
  busy.value = true
  error.value = ''
  try {
    const { text, ...fields } = draft.value
    const saved = await postJson(path, { ...fields, symbols: text.toUpperCase().split(/[\s,]+/).filter(Boolean) })
    draft.value = null
    await load()
    if (saved?.id) activeId.value = saved.id
    announceWatchlists()
  } catch (e) {
    failed(e)
    if (e.status === 409) await load()          // so that editing it again starts from the present list
  } finally {
    busy.value = false
  }
}

async function removeWatchlist(list) {
  if (!list || busy.value) return
  if (!window.confirm(`Delete watchlist "${list.name}" (${list.rows.length} symbols)? This cannot be undone.`)) return
  busy.value = true
  error.value = ''
  try {
    await requestJson(path + '/' + encodeURIComponent(list.id), { method: 'DELETE' })
    await load()
    announceWatchlists()
  } catch (e) {
    failed(e)
  } finally {
    busy.value = false
  }
}

// One ticker at a time, never the whole list: another window may have changed it since this page read it.
async function changeSymbol(method, symbol) {
  const list = activeList.value
  if (!list) return
  quickBusy.value = true
  error.value = ''
  try {
    await requestJson(watchlistSymbolUrl(props.profile.id, list.id, symbol), { method })
    await load()
    announceWatchlists()
  } catch (e) {
    failed(e)
  } finally {
    quickBusy.value = false
  }
}

function quickAddSymbol(rawSym) {
  const list = activeList.value
  const sym = String(rawSym || '').trim().toUpperCase()
  if (!list || !/^[A-Z][A-Z0-9.-]{0,15}$/.test(sym)) {
    error.value = 'Enter a valid stock or ETF ticker symbol.'
    return
  }
  const existing = list.rows.map(r => r.symbol)
  if (existing.includes(sym)) {
    quickQuery.value = ''
    quickSuggestions.value = []
    return
  }
  quickQuery.value = ''
  quickSuggestions.value = []
  quickIndex.value = -1
  changeSymbol('PUT', sym)
}

function removeSymbol(sym) {
  const list = activeList.value
  if (!list || quickBusy.value) return
  if (!list.rows.some(r => r.symbol !== sym)) {
    error.value = 'A watchlist needs at least one ticker. Use Delete watchlist to remove the whole list.'
    return
  }
  changeSymbol('DELETE', sym)
}

function onQuickInput() {
  error.value = ''
  quickIndex.value = -1
  clearTimeout(searchTimer)
  const q = quickQuery.value.trim()
  if (!q) {
    quickSuggestions.value = []
    return
  }
  searchTimer = setTimeout(async () => {
    const seq = ++searchSeq
    try {
      const data = await requestJson('/api/stocks/search?q=' + encodeURIComponent(q))
      if (seq !== searchSeq) return
      quickSuggestions.value = (data?.items ?? []).slice(0, 6)
    } catch {
      if (seq === searchSeq) quickSuggestions.value = []
    }
  }, 180)
}

function onQuickKeydown(event) {
  if (event.key === 'ArrowDown' && quickSuggestions.value.length) {
    event.preventDefault()
    quickIndex.value = (quickIndex.value + 1) % quickSuggestions.value.length
  } else if (event.key === 'ArrowUp' && quickSuggestions.value.length) {
    event.preventDefault()
    quickIndex.value = quickIndex.value <= 0 ? quickSuggestions.value.length - 1 : quickIndex.value - 1
  } else if (event.key === 'Enter') {
    event.preventDefault()
    if (quickIndex.value >= 0 && quickSuggestions.value[quickIndex.value]) {
      quickAddSymbol(quickSuggestions.value[quickIndex.value].symbol)
    } else if (quickQuery.value.trim()) {
      quickAddSymbol(quickQuery.value.trim())
    }
  } else if (event.key === 'Escape') {
    quickSuggestions.value = []
    quickIndex.value = -1
  }
}

function exportCsv() {
  if (!activeList.value || !visibleRows.value.length) return
  const csv = watchlistToCsv(visibleRows.value)
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = (activeList.value.name || 'watchlist').toLowerCase().replace(/[^a-z0-9]+/g, '-') + '.csv'
  a.click()
  URL.revokeObjectURL(url)
}

watch(activeId, () => {
  filterQuery.value = ''
  filterMode.value = 'all'
  if (activeList.value) fetchQuotes(activeList.value)
})

let stop
onMounted(() => {
  load()
  stop = onWatchlists(() => { if (!busy.value && !quickBusy.value) load() })      // its own changes are read already
  quoteTimer = setInterval(() => {
    if (!document.hidden && activeList.value) fetchQuotes(activeList.value)
  }, 30000)
})

onBeforeUnmount(() => {
  stop()
  clearInterval(quoteTimer)
  clearTimeout(searchTimer)
})
</script>

<template>
  <div class="watchlists-workspace" data-testid="watchlists-workspace">
    <div class="page-heading wl-header">
      <div>
        <span class="label">{{ profile.name }}</span>
        <h1>Watchlists</h1>
        <p>Live market quotes, portfolio weight breakdown, return tracking, and one-click links into {{ IS_LIVE ? 'Charts and Analyzer' : 'Charts, Analyzer, and Automation' }}.</p>
      </div>
      <div class="wl-head-actions">
        <button v-if="activeList" type="button" class="quiet" :disabled="quotesLoading" data-testid="watchlist-refresh-quotes" @click="fetchQuotes(activeList)">
          {{ quotesLoading ? 'Refreshing quotes…' : 'Refresh quotes' }}
        </button>
        <button class="primary-action" :disabled="!!draft || importing" @click="edit(null)">New watchlist</button>
      </div>
    </div>

    <p v-if="error" role="alert" class="wl-error">{{ error }}</p>

    <form v-if="draft" class="panel tool-panel wl-editor" @submit.prevent="save">
      <div class="wl-editor-head">
        <h2>{{ draft.id ? 'Edit watchlist' : 'New watchlist' }}</h2>
      </div>
      <div class="tool-form">
        <label>Name<input required maxlength="48" v-model="draft.name"></label>
        <label v-if="!IS_LIVE">
          <span>
            <img v-if="portfolios.find(p => p.id === draft.tag)?.webull" class="webull-logo" src="/webull.png" alt="Webull">
            Portfolio tag
          </span>
          <select v-model="draft.tag">
            <option :value="null">No tag</option>
            <option v-for="p in portfolios" :key="p.id" :value="p.id">
              {{ p.symbol }} {{ p.name }} · {{ accountKind(p).label }}
            </option>
          </select>
        </label>
        <label class="wl-tickers-field">Tickers, separated by commas
          <input v-model="draft.text" placeholder="SPY, NVDA, GLD, SLV">
        </label>
      </div>
      <HoldingsImport @change="draft.data = $event" @blocked="blocked = $event" />
      <p class="wl-editor-hint">Remove a ticker from the field to drop it. Imported CSV rows add or replace matching symbols.</p>
      <div class="wl-editor-actions">
        <button :disabled="blocked || busy" class="primary-action">Save watchlist</button>
        <button type="button" :disabled="busy" @click="draft = null">Cancel</button>
      </div>
    </form>

    <section v-if="!lists.length && !draft" class="panel tool-panel wl-empty">
      <h2>No watchlists yet</h2>
      <p>Create a watchlist by typing tickers or importing a broker holdings CSV to track live quotes, weights, and returns in one place.</p>
      <button class="primary-action" @click="edit(null)">Create your first watchlist</button>
    </section>

    <template v-if="activeList">
      <div v-if="lists.length > 1" class="wl-tabs" role="tablist" aria-label="Saved watchlists">
        <button
          v-for="item in lists"
          :key="item.id"
          type="button"
          role="tab"
          class="wl-tab"
          :class="{ active: item.id === activeList.id }"
          :aria-selected="item.id === activeList.id"
          :disabled="importing"
          @click="activeId = item.id"
        >
          <strong>{{ item.name }}</strong>
          <span class="wl-tab-count">{{ item.rows.length }}</span>
        </button>
      </div>

      <!-- Full-width KPI summary strip -->
      <section class="wl-kpi-grid" data-testid="watchlist-summary" aria-label="Watchlist summary">
        <article class="panel wl-kpi-card">
          <div class="kpi-label">
            <span>Total Market Value</span>
            <span class="kpi-pill" :class="{ 'is-live': summary.liveCount > 0 && useLivePrices }">
              {{ summary.liveCount > 0 && useLivePrices ? (summary.sources.map(s => s.toUpperCase()).join('/') || 'LIVE') : 'CSV' }}
            </span>
          </div>
          <strong class="kpi-val">{{ summary.totalValue == null ? '—' : money(summary.totalValue) }}</strong>
          <small class="kpi-sub">
            {{ summary.symbolCount }} {{ summary.symbolCount === 1 ? 'symbol' : 'symbols' }}
            <template v-if="summary.heldCount"> · {{ summary.heldCount }} {{ summary.heldCount === 1 ? 'held position' : 'held positions' }}</template>
            <template v-if="summary.totalBasis != null"> · Cost {{ money(summary.totalBasis) }}</template>
          </small>
        </article>

        <article class="panel wl-kpi-card">
          <div class="kpi-label"><span>Total Return</span></div>
          <strong
            class="kpi-val"
            :class="{ 'positive-change': (summary.totalGain ?? 0) > 0, 'negative-change': (summary.totalGain ?? 0) < 0 }"
          >
            {{ fmtSignedMoney(summary.totalGain) }}
          </strong>
          <small
            class="kpi-sub"
            :class="{ 'positive-change': (summary.totalGainPct ?? 0) > 0, 'negative-change': (summary.totalGainPct ?? 0) < 0 }"
          >
            {{ summary.totalGainPct == null ? 'Import holdings CSV for cost basis' : fmtPct(summary.totalGainPct) + ' vs cost basis' }}
          </small>
        </article>

        <article class="panel wl-kpi-card">
          <div class="kpi-label"><span>Today's Live Move</span></div>
          <strong
            class="kpi-val"
            :class="{ 'positive-change': (summary.totalDayChange ?? 0) > 0, 'negative-change': (summary.totalDayChange ?? 0) < 0 }"
          >
            {{ fmtSignedMoney(summary.totalDayChange) }}
          </strong>
          <small
            class="kpi-sub"
            :class="{ 'positive-change': (summary.totalDayChangePct ?? 0) > 0, 'negative-change': (summary.totalDayChangePct ?? 0) < 0 }"
          >
            <template v-if="summary.totalDayChangePct != null">{{ fmtPct(summary.totalDayChangePct) }} across held shares</template>
            <template v-else-if="summary.liveCount > 0">{{ summary.liveCount }}/{{ summary.symbolCount }} live quotes loaded</template>
            <template v-else>Waiting for live quotes</template>
          </small>
        </article>

        <article class="panel wl-kpi-card">
          <div class="kpi-label"><span>Breadth</span></div>
          <div class="kpi-breadth">
            <span class="positive-change">▲ {{ summary.gainers }}</span>
            <span class="negative-change">▼ {{ summary.losers }}</span>
            <span v-if="summary.flat" class="kpi-muted">• {{ summary.flat }}</span>
          </div>
          <div class="breadth-bar" aria-hidden="true">
            <span class="breadth-up" :style="{ width: gainersWidth + '%' }" />
            <span class="breadth-down" :style="{ width: losersWidth + '%' }" />
          </div>
          <small class="kpi-sub">
            <template v-if="summary.bestDay && summary.worstDay">
              Top {{ summary.bestDay.symbol }} ({{ fmtPct(summary.bestDay.dayChangePct) }}) · Lag {{ summary.worstDay.symbol }} ({{ fmtPct(summary.worstDay.dayChangePct) }})
            </template>
            <template v-else>Advancers vs decliners</template>
          </small>
        </article>

        <article class="panel wl-kpi-card">
          <div class="kpi-label"><span>Top Allocation</span></div>
          <strong class="kpi-val">
            <template v-if="summary.topHolding">
              {{ summary.topHolding.symbol }}
              <span v-if="summary.topHolding.weightPct != null" class="kpi-weight">{{ summary.topHolding.weightPct.toFixed(1) }}%</span>
            </template>
            <template v-else>—</template>
          </strong>
          <small class="kpi-sub">
            <template v-if="summary.topHolding">{{ money(summary.topHolding.marketValue) }} largest position</template>
            <template v-else>No position sizes recorded</template>
          </small>
        </article>
      </section>

      <!-- Active Watchlist Panel -->
      <section class="panel tool-panel wl-main-panel">
        <div class="wl-list-head">
          <div class="wl-list-meta">
            <h2>{{ activeList.name }}</h2>
            <span class="wl-meta-count">{{ activeList.rows.length }} {{ activeList.rows.length === 1 ? 'symbol' : 'symbols' }}</span>
            <span v-if="activeTagPortfolio" class="list-tag" :data-kind="accountKind(activeTagPortfolio).id">
              <img v-if="activeTagPortfolio.webull" class="webull-logo" src="/webull.png" alt="">
              {{ accountKind(activeTagPortfolio).short }} · {{ activeTagPortfolio.symbol }} {{ activeTagPortfolio.name }}
            </span>
            <span v-else-if="!IS_LIVE" class="wl-meta-muted">No portfolio tag</span>
            <small v-if="quotesUpdatedAt" class="wl-meta-muted">· Quotes {{ quotesUpdatedAt.toLocaleTimeString() }}</small>
          </div>
          <div class="wl-list-actions">
            <button type="button" class="quiet" :disabled="!visibleRows.length" @click="exportCsv">Export CSV</button>
            <button type="button" :disabled="!!draft || busy || importing" @click="edit(activeList)">Edit watchlist</button>
            <button type="button" class="quiet wl-delete-btn" :disabled="!!draft || busy || importing" data-testid="watchlist-delete" @click="removeWatchlist(activeList)">Delete</button>
          </div>
        </div>

        <div class="wl-toolbar">
          <div class="wl-quick-add">
            <input
              v-model="quickQuery"
              type="text"
              autocomplete="off"
              placeholder="+ Add ticker to watchlist (e.g. GLD, PLTR)…"
              aria-label="Add ticker to watchlist"
              data-testid="watchlist-quick-add"
              :disabled="quickBusy || !!draft || importing"
              @input="onQuickInput"
              @keydown="onQuickKeydown"
            >
            <button
              type="button"
              class="quiet"
              :disabled="quickBusy || !!draft || importing || !quickQuery.trim()"
              data-testid="watchlist-quick-add-btn"
              @click="quickAddSymbol(quickQuery)"
            >
              Add
            </button>
            <ul v-if="quickSuggestions.length" class="wl-suggest-menu" role="listbox" aria-label="Ticker suggestions">
              <li v-for="(item, idx) in quickSuggestions" :key="item.symbol">
                <button
                  type="button"
                  :class="{ active: idx === quickIndex }"
                  @mousedown.prevent="quickAddSymbol(item.symbol)"
                >
                  <strong>{{ item.symbol }}</strong>
                  <span>{{ item.name }}</span>
                </button>
              </li>
            </ul>
          </div>

          <input
            v-model="filterQuery"
            type="search"
            class="wl-filter-input"
            placeholder="Filter tickers…"
            aria-label="Filter watchlist tickers"
            data-testid="watchlist-filter-input"
          >

          <div class="wl-filter-pills" role="group" aria-label="Filter rows">
            <button
              v-for="[id, label] in [['all', 'All'], ['gainers', 'Gainers'], ['losers', 'Losers'], ['positions', 'Positions']]"
              :key="id"
              type="button"
              class="quiet"
              :aria-pressed="filterMode === id"
              @click="filterMode = id"
            >
              {{ label }}
            </button>
          </div>

          <div v-if="hasSnapshotData && summary.liveCount > 0" class="wl-basis-toggle" role="group" aria-label="Price source">
            <button type="button" class="quiet" :aria-pressed="useLivePrices" @click="useLivePrices = true">Live quotes</button>
            <button type="button" class="quiet" :aria-pressed="!useLivePrices" @click="useLivePrices = false">CSV snapshot</button>
          </div>
        </div>

        <div class="table-scroll wl-table-wrap">
          <table class="wl-table" data-testid="watchlist-table" :aria-label="`${activeList.name} holdings and quotes`">
            <thead>
              <tr>
                <th><button type="button" class="sort-btn" @click="toggleSort('symbol')">Ticker{{ sortMark('symbol') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('effectivePrice')">Price{{ sortMark('effectivePrice') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('dayChangePct')">Day Change{{ sortMark('dayChangePct') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('shares')">Shares{{ sortMark('shares') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('avgCost')">Avg Cost{{ sortMark('avgCost') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('marketValue')">Market Value{{ sortMark('marketValue') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('weightPct')">Weight{{ sortMark('weightPct') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('totalGain')">Gain / Loss{{ sortMark('totalGain') }}</button></th>
                <th class="num"><button type="button" class="sort-btn" @click="toggleSort('totalGainPct')">Return %{{ sortMark('totalGainPct') }}</button></th>
                <th class="actions-col">Actions</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!visibleRows.length">
                <td colspan="10" class="wl-no-match">No tickers match the current filter.</td>
              </tr>
              <tr v-for="r in visibleRows" :key="r.symbol" :data-symbol="r.symbol">
                <td>
                  <div class="wl-ticker-cell">
                    <StockIcon :symbol="r.symbol" />
                    <div class="wl-ticker-info">
                      <a class="wl-sym-link" :href="chartHref({ symbol: r.symbol })">{{ r.symbol }}</a>
                      <span v-if="r.priceMode" class="wl-src-tag" :class="r.priceMode === 'live' ? 'is-live' : 'is-csv'">
                        {{ r.priceMode === 'live' ? (r.quoteSource || 'live').toUpperCase() : 'CSV' }}
                      </span>
                    </div>
                  </div>
                </td>
                <td class="num strong-num">{{ fmtPrice(r.effectivePrice) }}</td>
                <td class="num">
                  <span
                    v-if="r.dayChangePct != null"
                    class="delta-pill"
                    :class="{ 'is-up': r.dayChangePct > 0, 'is-down': r.dayChangePct < 0 }"
                  >
                    {{ fmtPct(r.dayChangePct) }}
                  </span>
                  <small v-if="r.dayChange != null" class="sub-num" :class="{ 'positive-change': r.dayChange > 0, 'negative-change': r.dayChange < 0 }">
                    {{ fmtSignedMoney(r.dayChange) }}
                  </small>
                  <span v-if="r.dayChangePct == null && r.dayChange == null" class="muted-dash">—</span>
                </td>
                <td class="num">{{ fmtShares(r.shares) }}</td>
                <td class="num">{{ fmtPrice(r.avgCost) }}</td>
                <td class="num strong-num">{{ r.marketValue == null ? '—' : money(r.marketValue) }}</td>
                <td class="num">
                  <div v-if="r.weightPct != null" class="weight-cell">
                    <span>{{ r.weightPct.toFixed(1) }}%</span>
                    <div class="weight-track" aria-hidden="true">
                      <span class="weight-fill" :style="{ width: Math.min(100, r.weightPct) + '%' }" />
                    </div>
                  </div>
                  <span v-else class="muted-dash">—</span>
                </td>
                <td class="num strong-num" :class="{ 'positive-change': (r.totalGain ?? 0) > 0, 'negative-change': (r.totalGain ?? 0) < 0 }">
                  {{ r.totalGain == null ? '—' : money(r.totalGain) }}
                </td>
                <td class="num">
                  <span
                    v-if="r.totalGainPct != null"
                    class="delta-pill"
                    :class="{ 'is-up': r.totalGainPct > 0, 'is-down': r.totalGainPct < 0 }"
                  >
                    {{ fmtPct(r.totalGainPct) }}
                  </span>
                  <span v-else class="muted-dash">—</span>
                </td>
                <td class="actions-col">
                  <div class="row-actions">
                    <a class="row-link" :href="chartHref({ symbol: r.symbol })" title="Open Chart">Chart</a>
                    <a class="row-link" :href="routeHref('analyzer', { symbol: r.symbol })" title="Open Trade Analyzer">Analyze</a>
                    <a v-if="!IS_LIVE" class="row-link" :href="routeHref('automation', { symbol: r.symbol })" title="Configure Automation">Automate</a>
                    <button
                      type="button"
                      class="row-remove"
                      :disabled="quickBusy || !!draft || importing"
                      :aria-label="'Remove ' + r.symbol"
                      :title="'Remove ' + r.symbol + ' from watchlist'"
                      @click="removeSymbol(r.symbol)"
                    >
                      ×
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <ShowMore v-if="!draft" storage-key="watchlist-import" label="Import from a CSV">
          <CsvImport :key="activeList.id" kind="watchlist" :base="'/api/watchlists/' + activeList.id + '/import'" :name="activeList.name"
                     @applied="announceWatchlists()" @busy="importing = $event" @session-lost="emit('session-lost')" />
        </ShowMore>
      </section>
    </template>
  </div>
</template>

<style scoped>
.watchlists-workspace { display: grid; gap: 16px; width: 100%; }
.wl-header { align-items: flex-end; margin-bottom: 0; }
.wl-head-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.wl-error { margin: 0; padding: 10px 12px; border: 1px solid var(--term-sell); border-radius: 6px; background: var(--term-sell-soft); color: var(--term-neg); font-weight: 600; font-size: 13px; }
.wl-editor { display: grid; gap: 12px; }
.wl-editor-head h2 { margin: 0; font-size: 16px; }
.wl-tickers-field { flex: 1 1 280px; }
.wl-editor-hint { margin: 0; font-size: 12.5px; color: var(--term-text-muted); }
.wl-editor-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.wl-empty { text-align: center; padding: 36px 20px; display: grid; gap: 10px; justify-items: center; }
.wl-empty h2, .wl-empty p { margin: 0; max-width: 520px; }

.wl-tabs { display: flex; gap: 8px; flex-wrap: wrap; }
.wl-tab { display: inline-flex; align-items: center; gap: 8px; padding: 7px 14px; border: 1px solid var(--term-border-strong); border-radius: 8px; background: var(--term-surface); color: var(--term-text-muted); cursor: pointer; font-size: 13px; }
.wl-tab.active { border-color: var(--term-accent); color: var(--term-text); background: var(--term-accent-soft); }
.wl-tab-count { font: 600 11px/1 var(--term-mono); padding: 2px 6px; border-radius: 999px; background: var(--term-surface-alt, #84958a22); }

.wl-kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
.wl-kpi-card { padding: 14px 16px; margin: 0; display: grid; gap: 6px; align-content: start; }
.kpi-label { display: flex; justify-content: space-between; align-items: center; gap: 8px; font: 600 11px/1.2 var(--term-mono); text-transform: uppercase; letter-spacing: .05em; color: var(--term-text-muted); }
.kpi-pill { padding: 2px 6px; border-radius: 4px; border: 1px solid var(--term-border-strong); font-size: 10px; }
.kpi-pill.is-live { color: var(--term-buy); border-color: var(--term-buy); background: var(--term-buy-soft); }
.kpi-val { font: 700 22px/1.2 var(--term-mono); font-variant-numeric: tabular-nums; display: flex; align-items: baseline; gap: 8px; }
.kpi-weight { font-size: 13px; color: var(--term-accent); }
.kpi-sub { font-size: 12px; color: var(--term-text-muted); font-variant-numeric: tabular-nums; }
.kpi-breadth { display: flex; align-items: baseline; gap: 12px; font: 700 18px/1.2 var(--term-mono); }
.kpi-muted { color: var(--term-text-muted); font-size: 14px; }
.breadth-bar { display: flex; height: 6px; border-radius: 999px; overflow: hidden; background: var(--term-border); }
.breadth-up { background: var(--term-buy, #1ea874); }
.breadth-down { background: var(--term-sell, #dc2626); }

.wl-main-panel { display: grid; gap: 14px; padding: 18px 20px; }
.wl-list-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.wl-list-meta { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.wl-list-meta h2 { margin: 0; font-size: 18px; }
.wl-meta-count { font: 600 12px/1 var(--term-mono); padding: 3px 8px; border-radius: 999px; border: 1px solid var(--term-border-strong); color: var(--term-text-muted); }
.wl-meta-muted { font-size: 12.5px; color: var(--term-text-muted); }
.wl-list-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.wl-delete-btn:hover:not(:disabled) { color: var(--term-neg); border-color: var(--term-sell); }

.wl-toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.wl-quick-add { position: relative; display: flex; gap: 6px; flex: 1 1 260px; max-width: 380px; min-width: 210px; }
.wl-quick-add input { flex: 1 1 auto; min-width: 0; padding: 7px 10px; font: inherit; font-size: 13px; border: 1px solid var(--term-border-strong); border-radius: 6px; background: var(--term-surface); color: var(--term-text); }
.wl-suggest-menu { position: absolute; left: 0; right: 0; top: calc(100% + 4px); z-index: 30; list-style: none; margin: 0; padding: 4px; border: 1px solid var(--term-border-strong); border-radius: 6px; background: var(--term-surface); box-shadow: 0 10px 24px rgba(0,0,0,.15); }
.wl-suggest-menu button { width: 100%; display: flex; justify-content: space-between; gap: 10px; padding: 6px 8px; border: 0; border-radius: 4px; background: transparent; color: var(--term-text); font-size: 12.5px; text-align: left; cursor: pointer; }
.wl-suggest-menu button:hover, .wl-suggest-menu button.active { background: var(--term-accent-soft); }
.wl-suggest-menu span { color: var(--term-text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.wl-filter-input { padding: 7px 10px; font: inherit; font-size: 13px; border: 1px solid var(--term-border-strong); border-radius: 6px; background: var(--term-surface); color: var(--term-text); min-width: 150px; }
.wl-filter-pills, .wl-basis-toggle { display: inline-flex; gap: 4px; flex-wrap: wrap; }
.wl-filter-pills button[aria-pressed="true"], .wl-basis-toggle button[aria-pressed="true"] { border-color: var(--term-accent); color: var(--term-accent); font-weight: 700; background: var(--term-accent-soft); }

.wl-table-wrap { width: 100%; overflow-x: auto; }
.wl-table { width: 100%; border-collapse: collapse; font-size: 13.5px; font-variant-numeric: tabular-nums; }
.wl-table thead th { padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--term-border-strong); background: var(--term-surface-alt, transparent); white-space: nowrap; }
.wl-table tbody td { padding: 10px; border-bottom: 1px solid var(--term-border); vertical-align: middle; white-space: nowrap; }
.wl-table tbody tr:hover { background: var(--term-surface-alt, #65897610); }
.wl-table .num { text-align: right; }
.wl-table .strong-num { font-weight: 650; }
.sort-btn { border: 0; background: transparent; padding: 0; font: 700 11px/1.2 var(--term-mono); text-transform: uppercase; letter-spacing: .04em; color: var(--term-text-muted); cursor: pointer; }
.sort-btn:hover { color: var(--term-text); }

.wl-ticker-cell { display: inline-flex; align-items: center; gap: 10px; }
.wl-ticker-cell :deep(.stock-icon) { width: 30px; height: 30px; border-radius: 7px; font-size: 11px; }
.wl-ticker-info { display: flex; align-items: center; gap: 6px; }
.wl-sym-link { font: 700 14px/1.2 var(--term-mono); text-decoration: none; }
.wl-sym-link:hover { text-decoration: underline; }
.wl-src-tag { font: 600 9.5px/1.2 var(--term-mono); padding: 1px 5px; border-radius: 3px; border: 1px solid var(--term-border-strong); color: var(--term-text-dim); }
.wl-src-tag.is-live { color: var(--term-buy); border-color: var(--term-buy); }

.delta-pill { display: inline-block; padding: 2px 7px; border-radius: 4px; font: 650 12px/1.3 var(--term-mono); background: var(--term-surface-alt, #84958a18); color: var(--term-text-muted); }
.delta-pill.is-up { color: var(--term-pos, #15803d); background: var(--term-buy-soft, #dcfce7); }
.delta-pill.is-down { color: var(--term-neg, #b91c1c); background: var(--term-sell-soft, #fee2e2); }
.sub-num { display: block; font-size: 11.5px; margin-top: 2px; }
.muted-dash { color: var(--term-text-dim); }

.weight-cell { display: grid; justify-items: end; gap: 4px; min-width: 78px; }
.weight-track { width: 72px; height: 5px; border-radius: 999px; background: var(--term-border); overflow: hidden; }
.weight-fill { display: block; height: 100%; border-radius: 999px; background: var(--term-accent, #286b55); }

.actions-col { text-align: right; }
.row-actions { display: inline-flex; align-items: center; gap: 6px; }
.row-link { font-size: 12px; font-weight: 600; padding: 4px 8px; border: 1px solid var(--term-border-strong); border-radius: 5px; text-decoration: none; color: var(--term-text); }
.row-link:hover { border-color: var(--term-accent); color: var(--term-accent); }
.row-remove { font-size: 14px; font-weight: 700; line-height: 1; padding: 4px 7px; border: 1px solid transparent; border-radius: 5px; background: transparent; color: var(--term-text-muted); cursor: pointer; }
.row-remove:hover:not(:disabled) { border-color: var(--term-sell); color: var(--term-neg); }
.wl-no-match { text-align: center; padding: 24px; color: var(--term-text-muted); }

@media (max-width: 720px) {
  .wl-main-panel { padding: 14px 12px; }
  .wl-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>

<style>
.list-tag { display: inline-flex; align-items: center; gap: 5px; padding: 2px 7px; border: 1px solid var(--term-border-strong); border-radius: 4px; font: 600 11.5px/1.4 var(--term-mono); color: var(--term-text-muted); }
.list-tag[data-kind="webull_paper"] { color: #0b5cad; }
.list-tag .webull-logo { width: 12px; height: 12px; }
[data-theme=dark] #app .list-tag { color: var(--term-text-muted); }
[data-theme=dark] #app .list-tag[data-kind="webull_paper"] { color: #60a5fa; }
</style>
