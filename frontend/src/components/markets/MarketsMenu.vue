<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { MARKET_NAV_ITEMS, MULTI_ASSET_VIEWS } from '../../routes'

const props = defineProps({
  currentView: { type: String, default: '' },
  overview: { type: Object, default: null },
})

const open = ref(false)
const root = ref(null)

const isMarketView = computed(() => MULTI_ASSET_VIEWS.includes(props.currentView))
const activeLabel = computed(() => {
  const match = MARKET_NAV_ITEMS.find(item => item.view === props.currentView && item.assetClass !== 'equities')
  return match ? `Markets: ${match.label.split(' ')[0]}` : 'Markets'
})
const totalActiveAuto = computed(() => Number(props.overview?.total_active_automations || 0))

function countFor(assetClass) {
  return Number(props.overview?.by_class?.[assetClass]?.active_automations || 0)
}

function onDocClick(event) {
  if (!root.value?.contains(event.target)) open.value = false
}
function onKey(event) {
  if (event.key === 'Escape') open.value = false
}

onMounted(() => {
  document.addEventListener('pointerdown', onDocClick)
  document.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocClick)
  document.removeEventListener('keydown', onKey)
})
</script>

<template>
  <div ref="root" class="markets-menu" data-testid="markets-menu">
    <button type="button" class="markets-trigger" :class="{ active: isMarketView }"
            aria-haspopup="menu" :aria-expanded="open" @click="open = !open">
      <span>{{ activeLabel }}</span>
      <span v-if="totalActiveAuto > 0" class="markets-dot" :title="totalActiveAuto + ' multi-asset automation(s) active'">{{ totalActiveAuto }}</span>
      <span class="caret" aria-hidden="true">▾</span>
    </button>
    <div v-if="open" class="markets-popover" role="menu" aria-label="Asset classes">
      <a v-for="item in MARKET_NAV_ITEMS" :key="item.view" :href="item.href" role="menuitem"
         class="markets-item" :aria-current="currentView === item.view ? 'page' : undefined"
         @click="open = false">
        <span class="m-icon" aria-hidden="true">{{ item.icon }}</span>
        <span class="m-text">
          <strong>{{ item.label }}</strong>
          <small>{{ item.subtitle }}</small>
        </span>
        <span v-if="countFor(item.assetClass) > 0" class="m-auto" title="Automation running">
          ▶ {{ countFor(item.assetClass) }}
        </span>
      </a>
    </div>
  </div>
</template>

<style scoped>
.markets-menu { position: relative; display: inline-flex; align-items: center; }
.markets-trigger {
  display: inline-flex; align-items: center; gap: 4px; padding: 5px 8px;
  border: 1px solid transparent; border-radius: 6px; background: transparent;
  color: inherit; font: inherit; font-size: 13.5px; font-weight: 500; cursor: pointer; white-space: nowrap;
}
.markets-trigger:hover, .markets-trigger[aria-expanded="true"] { background: rgba(40, 107, 85, 0.10); }
.markets-trigger.active { font-weight: 700; border-color: rgba(40, 107, 85, 0.35); background: rgba(40, 107, 85, 0.12); }
.markets-dot {
  display: inline-grid; place-items: center; min-width: 16px; height: 16px; padding: 0 4px;
  border-radius: 99px; background: #15803d; color: #fff; font-size: 10.5px; font-weight: 700;
}
.caret { font-size: 11px; opacity: 0.75; }
.markets-popover {
  position: absolute; top: calc(100% + 6px); left: 0; z-index: 350;
  width: min(320px, 90vw); padding: 6px;
  border: 1px solid var(--term-border-strong, #c7d6cb); border-radius: 8px;
  background: var(--term-surface, #fff); color: var(--term-text, #111);
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.18);
  display: grid; gap: 2px;
}
.markets-item {
  display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 6px;
  color: inherit; text-decoration: none;
}
.markets-item:hover { background: var(--term-accent-soft, #eef5f0); }
.markets-item[aria-current="page"] { background: var(--term-accent-soft, #e3f0e7); box-shadow: inset 3px 0 0 #286b55; }
.m-icon { display: grid; place-items: center; width: 28px; height: 28px; border-radius: 6px; background: rgba(128,128,128,0.12); font-size: 15px; flex: none; }
.m-text { display: grid; gap: 1px; min-width: 0; flex: 1; }
.m-text strong { font-size: 13px; }
.m-text small { font-size: 11.5px; color: var(--term-text-muted, #5e7267); }
.m-auto { font-size: 11px; font-weight: 700; color: #15803d; white-space: nowrap; }
</style>
