<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  DEFAULT_NEWS_LIMIT, createNewsPoller, formatNewsAge, newsPanelState, newsUrl, normalizeTicker, sentimentFor,
} from '../newsFeed'

const props = defineProps({
  symbol: { type: String, default: '' },
  choices: { type: Array, default: () => [] },
  limit: { type: Number, default: DEFAULT_NEWS_LIMIT },
})

const selected = ref(normalizeTicker(props.symbol))
const draft = ref(selected.value)
const market = ref(null)
const ticker = ref(null)
const failed = ref({ market: false, ticker: false })
const lastSuccess = ref({ market: NaN, ticker: NaN })
const now = ref(Date.now())
const tickerChoices = computed(() => [...new Set([selected.value, ...props.choices.map(normalizeTicker)].filter(Boolean))])
const marketUrl = computed(() => newsUrl('', props.limit))
const tickerUrl = computed(() => selected.value ? newsUrl(selected.value, props.limit) : '')

function urls() { return [marketUrl.value, tickerUrl.value].filter(Boolean) }

const poller = createNewsPoller({
  urls: urls(),
  onResult(url, result) {
    const key = url === marketUrl.value ? 'market' : url === tickerUrl.value ? 'ticker' : ''
    if (!key) return
    if (key === 'market') market.value = result; else ticker.value = result
    failed.value = { ...failed.value, [key]: false }
    if (['ok', 'empty'].includes(result.status)) lastSuccess.value = { ...lastSuccess.value, [key]: Date.now() }
  },
  onError(url) {
    const key = url === marketUrl.value ? 'market' : url === tickerUrl.value ? 'ticker' : ''
    if (key) failed.value = { ...failed.value, [key]: true }
  },
})

watch(() => props.symbol, value => {
  const next = normalizeTicker(value)
  if (next && !selected.value) { selected.value = next; draft.value = next }
})
watch(selected, () => { ticker.value = null; failed.value = { ...failed.value, ticker: false }; poller.setUrls(urls()) })

function choose() {
  const next = normalizeTicker(draft.value)
  if (next !== selected.value) selected.value = next
}

const sections = computed(() => {
  const list = [{ key: 'market', title: 'Market & macro', result: market.value }]
  if (selected.value) list.push({ key: 'ticker', title: selected.value, result: ticker.value })
  return list.map(section => {
    const items = section.result?.items ?? []
    const shown = section.key === 'market'
      ? [...items].sort((a, b) => Number(b.macro) - Number(a.macro) || (b.publishedMs || 0) - (a.publishedMs || 0))
      : items
    return {
      ...section,
      items: shown,
      state: newsPanelState(section.result, { nowMs: now.value, lastSuccessMs: lastSuccess.value[section.key], failed: failed.value[section.key] }),
    }
  })
})
const unavailable = computed(() => market.value?.status === 'unavailable')
const published = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short' })
const stamp = ms => Number.isFinite(ms) ? published.format(ms) : ''

let clock
function onVisibility() { poller.visibilityChanged() }
onMounted(() => {
  poller.start()
  clock = setInterval(() => { if (!document.hidden) now.value = Date.now() }, 30_000)
  document.addEventListener('visibilitychange', onVisibility)
})
onBeforeUnmount(() => {
  poller.stop()
  clearInterval(clock)
  document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<template>
  <section class="panel news-panel" aria-labelledby="news-heading" data-testid="news-panel">
    <div class="line">
      <h2 id="news-heading">News <small>Massive · read-only</small></h2>
      <form v-if="!unavailable" class="news-symbol" @submit.prevent="choose">
        <label for="news-ticker">Ticker news</label>
        <input id="news-ticker" v-model="draft" list="news-ticker-choices" maxlength="16" spellcheck="false"
               autocomplete="off" placeholder="SPY" @change="choose">
        <datalist id="news-ticker-choices"><option v-for="s in tickerChoices" :key="s" :value="s" /></datalist>
        <button type="submit">Show</button>
        <button type="button" @click="poller.refresh()">Refresh</button>
      </form>
    </div>
    <p v-if="unavailable" role="status" data-testid="news-unavailable">Massive news is not configured on this backend. Add the API key to the local environment to show headlines.</p>
    <div v-else class="news-columns">
      <div v-for="section in sections" :key="section.key" class="news-column" :data-testid="'news-' + section.key">
        <h3>{{ section.title }}
          <small v-if="section.result && Number.isFinite(section.result.fetchedAtMs)">Updated {{ formatNewsAge(section.result.fetchedAtMs, now) }}</small></h3>
        <p v-if="section.state.kind !== 'ok'" :role="section.state.kind === 'error' ? 'alert' : 'status'"
           :class="'news-state news-' + section.state.kind">{{ section.state.message }}</p>
        <ul v-if="section.items.length">
          <li v-for="item in section.items" :key="item.id">
            <a v-if="item.url" :href="item.url" target="_blank" rel="noopener noreferrer nofollow">{{ item.title }}</a>
            <strong v-else>{{ item.title }}</strong>
            <small>
              <span v-if="item.macro" class="news-tag">Macro</span>
              <span v-if="sentimentFor(item, section.key === 'ticker' ? selected : '')" class="news-tag"
                    :class="{ 'positive-change': sentimentFor(item, section.key === 'ticker' ? selected : '') === 'positive',
                              'negative-change': sentimentFor(item, section.key === 'ticker' ? selected : '') === 'negative' }">
                {{ sentimentFor(item, section.key === 'ticker' ? selected : '') }}
              </span>
              {{ item.publisher || 'Unknown publisher' }}
              <template v-if="Number.isFinite(item.publishedMs)"> · <time :datetime="item.publishedUtc" :title="stamp(item.publishedMs)">{{ formatNewsAge(item.publishedMs, now) }}</time></template>
              <template v-if="item.tickers.length"> · {{ item.tickers.slice(0, 4).join(', ') }}</template>
            </small>
          </li>
        </ul>
      </div>
    </div>
    <small>Headlines refresh about every 90 seconds while this tab is visible. Publisher text is untrusted. Automation reads news only when a run turns off Ignore news.</small>
  </section>
</template>

<style scoped>
.news-panel { padding:24px; margin-bottom:22px; }
.line { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px; }
h2 small { display:inline; margin-left:8px; }
.news-symbol { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.news-symbol label { font-size:12px; color:#6a7b70; }
.news-symbol input { width:7rem; border:1px solid #d3ded5; border-radius:6px; padding:8px 10px; background:#f8faf7; color:#284c3f; font:inherit; text-transform:uppercase; }
.news-symbol button { padding:7px 12px; }
.news-columns { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr)); gap:22px; margin:16px 0 8px; }
.news-column h3 { margin:0 0 6px; font-size:15px; display:flex; align-items:baseline; justify-content:space-between; gap:8px; }
.news-column h3 small { margin:0; }
.news-column ul { list-style:none; padding:0; margin:0; }
.news-column li { padding:11px 0; border-top:1px solid #e4ebe5; }
.news-column li a, .news-column li strong { font-size:14px; line-height:1.4; font-weight:600; text-decoration:none; overflow-wrap:anywhere; }
.news-column li a:hover { text-decoration:underline; }
.news-column li small { display:block; margin-top:4px; }
.news-tag { display:inline-block; font-size:10px; font-weight:700; text-transform:uppercase; letter-spacing:.6px; padding:1px 6px; margin-right:6px; border:1px solid #c9d6cd; border-radius:4px; }
.news-state { font-size:13px; color:#52665b; }
.news-stale { color:#8a6d1f; }
</style>
