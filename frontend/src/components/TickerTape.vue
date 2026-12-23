<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJson } from '../api'
import { chartHref } from '../routes'
import { TAPE_POLL_MS, TAPE_SECONDS_PER_ITEM, staleLabel, tapeEntry, tapeSource, tapeSymbols } from '../tickerTape'

const props = defineProps({ holdings: { type: Array, default: () => [] } })

const items = ref([])
const failed = ref(false)
const lastSuccess = ref(0)
const clock = ref(Date.now())
const stale = computed(() => failed.value && items.value.length > 0)
const flashes = ref({})
const symbols = computed(() => tapeSymbols(props.holdings))
const entries = computed(() => items.value.map(item => ({ ...tapeEntry(item), flash: flashes.value[item.symbol] || '' })))
const source = computed(() => failed.value && !items.value.length ? 'Offline'
  : stale.value ? staleLabel(lastSuccess.value, clock.value) : tapeSource(items.value))
const duration = computed(() => `${Math.max(20, entries.value.length * TAPE_SECONDS_PER_ITEM)}s`)

let timer, pending, flashTimer
async function refresh() {
  clock.value = Date.now()
  if (document.hidden || pending) return
  const controller = new AbortController()
  pending = controller
  try {
    const next = await requestJson('/api/stocks/tape?' + new URLSearchParams({ symbols: symbols.value.join(',') }), { signal: controller.signal })
    const before = Object.fromEntries(items.value.map(item => [item.symbol, item.last]))
    const changed = {}
    for (const item of next.items ?? []) {
      const previous = before[item.symbol]
      if (Number.isFinite(previous) && Number.isFinite(item.last) && previous !== item.last) changed[item.symbol] = item.last > previous ? 'tick-up' : 'tick-down'
    }
    items.value = next.items ?? []
    failed.value = false
    lastSuccess.value = Date.now()
    if (Object.keys(changed).length) {
      flashes.value = changed
      clearTimeout(flashTimer)
      flashTimer = setTimeout(() => { flashes.value = {} }, 900)
    }
  } catch {
    if (!controller.signal.aborted) failed.value = true
  } finally {
    if (pending === controller) pending = undefined
  }
}

watch(() => symbols.value.join(','), () => { pending?.abort(); pending = undefined; refresh() })
function onVisibility() { if (!document.hidden) refresh() }
onMounted(() => {
  refresh()
  timer = setInterval(refresh, TAPE_POLL_MS)
  document.addEventListener('visibilitychange', onVisibility)
})
onBeforeUnmount(() => {
  clearInterval(timer)
  clearTimeout(flashTimer)
  pending?.abort()
  document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<template>
  <section class="ticker-tape" aria-label="Market ticker tape">
    <span class="tape-badge" :class="{ offline: stale || source === 'Offline' || source === 'No quotes' }" :title="'Quotes: ' + source">
      <i aria-hidden="true"></i>{{ source }}
    </span>
    <div class="tape-window">
      <div v-if="entries.length" class="tape-track" :class="{ 'tape-stale': stale }" :style="{ animationDuration: duration }">
        <ul v-for="copy in 2" :key="copy" class="tape-run" :aria-hidden="copy === 2 ? 'true' : undefined">
          <li v-for="entry in entries" :key="entry.symbol">
            <a :href="chartHref({ symbol: entry.symbol })" :tabindex="copy === 2 ? -1 : undefined"
               :title="`${entry.symbol} ${entry.price} ${entry.change} ${entry.percent}${entry.delayed ? ' (delayed)' : ''}`">
              <span class="tape-sym">{{ entry.symbol }}</span>
              <span class="tape-px" :class="entry.flash">{{ entry.price }}</span>
              <span class="tape-chg" :class="'tape-' + entry.direction">{{ entry.arrow }} {{ entry.change }} <small>{{ entry.percent }}</small></span>
            </a>
          </li>
        </ul>
      </div>
      <p v-else class="tape-empty">{{ failed ? 'Ticker unavailable · retrying' : 'Loading quotes…' }}</p>
    </div>
  </section>
</template>

<style>
.ticker-tape {
  --tape-bg: #05080b;
  --tape-up: #2fe38b;
  --tape-down: #ff5a52;
  --tape-flat: #9aa7b1;
  position: relative;
  display: flex;
  align-items: stretch;
  height: 34px;
  overflow: hidden;
  background: var(--tape-bg);
  border-block: 1px solid #1b242c;
  color: #e9eef2;
  font: 600 13px/1 "JetBrains Mono", "SF Mono", "Cascadia Mono", Consolas, ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  letter-spacing: .02em;
  text-transform: uppercase;
}
.tape-badge {
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
  padding: 0 12px;
  background: #0c1217;
  border-right: 1px solid #1b242c;
  color: #9aa7b1;
  font-size: 10.5px;
  letter-spacing: .08em;
  box-shadow: 8px 0 12px var(--tape-bg);
}
.tape-badge i { width: 7px; height: 7px; border-radius: 50%; background: var(--tape-up); box-shadow: 0 0 6px var(--tape-up); }
.tape-badge.offline i { background: var(--tape-down); box-shadow: 0 0 6px var(--tape-down); }
.tape-window { position: relative; flex: 1 1 auto; min-width: 0; overflow: hidden; }
.tape-window::after {
  content: "";
  position: absolute;
  inset: 0 0 0 auto;
  width: 40px;
  background: linear-gradient(90deg, transparent, var(--tape-bg));
  pointer-events: none;
}
.tape-track { display: flex; width: max-content; height: 100%; animation: tape-scroll linear infinite; }
.ticker-tape:hover .tape-track, .ticker-tape:focus-within .tape-track { animation-play-state: paused; }
.tape-run { display: flex; align-items: center; margin: 0; padding: 0; list-style: none; }
.tape-run li { display: flex; align-items: center; }
.tape-run li::after { content: ""; width: 4px; height: 4px; margin: 0 16px; border-radius: 50%; background: #2a3640; }
.tape-run a { display: inline-flex; align-items: baseline; gap: 8px; color: inherit; text-decoration: none; white-space: nowrap; }
.tape-run a:hover .tape-sym, .tape-run a:focus-visible .tape-sym { color: #ffc24a; }
.tape-run a:focus-visible { outline: 1px solid #ffc24a; outline-offset: 3px; }
.tape-sym { background: none; color: #fff; font-weight: 800; text-shadow: 0 0 6px #ffffff40; }
.tape-px { color: #d6dde3; background: none; transition: color .7s ease; }
.tape-px.tick-up { color: var(--tape-up); transition: none; }
.tape-px.tick-down { color: var(--tape-down); transition: none; }
.tape-chg { font-weight: 700; background: none; }
.tape-chg small { font-size: inherit; color: inherit; opacity: .8; }
.tape-chg.tape-up { color: var(--tape-up); text-shadow: 0 0 6px #2fe38b55; }
.tape-chg.tape-down { color: var(--tape-down); text-shadow: 0 0 6px #ff5a5255; }
.tape-chg.tape-flat { color: var(--tape-flat); }
.tape-empty { margin: 0; padding: 0 14px; line-height: 34px; color: #9aa7b1; font-size: 11px; }
@keyframes tape-scroll { from { transform: translateX(0); } to { transform: translateX(-50%); } }
@media (prefers-reduced-motion: reduce) {
  .tape-track { animation: none; }
  .tape-window { overflow-x: auto; }
  .tape-run[aria-hidden="true"] { display: none; }
}
.tape-stale { opacity: 0.55; }
</style>
