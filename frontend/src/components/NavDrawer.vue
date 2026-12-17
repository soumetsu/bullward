<script setup>
import { nextTick, ref, watch } from 'vue'
import { portfolioLabel } from '../portfolioFormatting'

const props = defineProps({
  open: Boolean,
  view: String,
  invalidRoute: [String, Boolean],
  navItems: { type: Array, default: () => [] },
  settingsItems: { type: Array, default: () => [] },
  profile: Object,
  portfolio: Object,
  portfolios: { type: Array, default: () => [] },
  portfolioLocked: Boolean,
  profileHref: String,
  paperHref: String,
  dark: Boolean,
  tape: Boolean,
})
const emit = defineEmits(['close', 'select-portfolio', 'toggle-dark', 'toggle-tape'])

const panel = ref(null)
const current = item => (props.view === item.view && !props.invalidRoute ? 'page' : undefined)

watch(() => props.open, async open => {
  if (!open) return
  await nextTick()
  panel.value?.querySelector('a, button, select')?.focus({ preventScroll: true })
})

// Keep Tab inside the open drawer so keyboard users do not wander behind the overlay.
function trapFocus(event) {
  if (event.key !== 'Tab' || !panel.value) return
  const focusable = [...panel.value.querySelectorAll('a[href], button:not(:disabled), select:not(:disabled), input:not(:disabled)')]
  if (!focusable.length) return
  const first = focusable[0]
  const last = focusable.at(-1)
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
}
</script>

<template>
  <div v-show="open" class="nav-drawer-layer" @keydown.esc="emit('close')" @keydown="trapFocus">
    <div class="nav-drawer-scrim" aria-hidden="true" @click="emit('close')"></div>
    <aside id="nav-drawer" ref="panel" class="nav-drawer" role="dialog" aria-modal="true" aria-label="Menu">
      <div class="drawer-head">
        <span class="drawer-title">Bullward</span>
        <button type="button" class="drawer-close" aria-label="Close menu" @click="emit('close')">✕</button>
      </div>

      <section class="drawer-section drawer-profile" aria-label="Profile">
        <div class="drawer-identity">
          <span class="drawer-avatar" aria-hidden="true">{{ profile?.avatar || '👤' }}</span>
          <div>
            <strong>{{ profile?.name || 'Loading profile…' }}</strong>
            <small>{{ portfolio ? portfolioLabel(portfolio) : 'No portfolio selected' }}</small>
          </div>
        </div>
        <label v-if="portfolios.length" class="drawer-field">Active portfolio
          <select :value="portfolio?.id" :disabled="portfolioLocked" @change="emit('select-portfolio', $event.target.value)">
            <option v-for="item in portfolios" :key="item.id" :value="item.id">{{ item.name }}</option>
          </select>
        </label>
        <a class="drawer-link" :href="profileHref" :aria-current="view === 'profile' ? 'page' : undefined">Profile &amp; accounts</a>
        <a class="drawer-link" :href="paperHref" :aria-current="view === 'paper' ? 'page' : undefined">Paper portfolios</a>
      </section>

      <nav class="drawer-section" aria-label="Pages">
        <h2>Workspace</h2>
        <a v-for="item in navItems" :key="item.view" class="drawer-link" :href="item.href" :aria-current="current(item)">{{ item.label }}</a>
      </nav>

      <nav class="drawer-section" aria-label="Settings and tools">
        <h2>Settings &amp; tools</h2>
        <a v-for="item in settingsItems" :key="item.view" class="drawer-link" :href="item.href" :aria-current="current(item)">{{ item.label }}</a>
      </nav>

      <section class="drawer-section" aria-label="Display">
        <h2>Display</h2>
        <button type="button" class="drawer-switch" role="switch" :aria-checked="dark" @click="emit('toggle-dark')">
          <span>Dark mode</span><i aria-hidden="true"></i>
        </button>
        <button type="button" class="drawer-switch" role="switch" :aria-checked="tape" @click="emit('toggle-tape')">
          <span>Ticker tape</span><i aria-hidden="true"></i>
        </button>
      </section>
    </aside>
  </div>
</template>

<style>
.menu-button { display: inline-grid; place-items: center; flex: none; width: 40px; height: 40px; padding: 0; border: 1px solid #d5e2d7; border-radius: 8px; background: #f7faf7; color: inherit; cursor: pointer; }
.menu-button:hover, .menu-button[aria-expanded="true"] { background: #e9f3eb; border-color: #9ebdac; }
.header-start { display: flex; align-items: center; gap: 12px; flex: none; }
.nav-drawer-layer { position: fixed; inset: 0; z-index: 400; }
.nav-drawer-scrim { position: absolute; inset: 0; background: #0a141080; animation: drawer-fade .15s ease-out; }
.nav-drawer {
  position: absolute; inset: 0 auto 0 0; width: min(320px, 88vw); overflow-y: auto; overscroll-behavior: contain;
  display: flex; flex-direction: column; gap: 4px; padding: 0 0 18px; box-sizing: border-box;
  background: #fff; border-right: 1px solid #c7d6cb; box-shadow: 10px 0 32px #102f2233;
  animation: drawer-in .18s ease-out;
}
.drawer-head { position: sticky; top: 0; z-index: 1; display: flex; align-items: center; justify-content: space-between; height: 56px; padding: 0 14px 0 18px; background: inherit; border-bottom: 1px solid #e3ebe5; }
.drawer-title { font-weight: 750; letter-spacing: -.2px; }
.drawer-close { width: 34px; height: 34px; padding: 0; border-radius: 8px; }
.drawer-section { display: grid; gap: 2px; padding: 12px 10px 8px; border-bottom: 1px solid #edf2ee; }
.drawer-section:last-child { border-bottom: 0; }
.drawer-section h2 { margin: 0 8px 6px; font-size: 10.5px; font-weight: 700; letter-spacing: .09em; text-transform: uppercase; color: #6a7d72; }
.drawer-identity { display: flex; align-items: center; gap: 12px; padding: 4px 8px 10px; }
.drawer-identity div { display: grid; gap: 3px; min-width: 0; }
.drawer-identity strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.drawer-identity small { color: #5e7267; font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.drawer-avatar { display: grid; place-items: center; flex: none; width: 42px; height: 42px; border: 1px solid #d5e2d7; border-radius: 10px; background: #f3f8f4; font-size: 22px; }
.drawer-field { display: grid; gap: 4px; margin: 0 8px 8px; font-size: 12px; color: #5e7267; }
.drawer-field select { width: 100%; }
.drawer-link { display: block; padding: 9px 10px; border-radius: 7px; color: inherit; text-decoration: none; font-size: 14px; }
.drawer-link:hover { background: #eef5f0; }
.drawer-link[aria-current="page"] { background: #e3f0e7; font-weight: 700; box-shadow: inset 3px 0 0 #286b55; }
.drawer-switch { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 9px 10px; border: 0; border-radius: 7px; background: transparent; color: inherit; font: inherit; font-size: 14px; text-align: left; cursor: pointer; }
.drawer-switch:hover { background: #eef5f0; }
.drawer-switch i { position: relative; width: 34px; height: 19px; border-radius: 10px; background: #c3cfc7; transition: background .15s; }
.drawer-switch i::after { content: ""; position: absolute; top: 2px; left: 2px; width: 15px; height: 15px; border-radius: 50%; background: #fff; transition: transform .15s; }
.drawer-switch[aria-checked="true"] i { background: #286b55; }
.drawer-switch[aria-checked="true"] i::after { transform: translateX(15px); }
@keyframes drawer-in { from { transform: translateX(-100%); } to { transform: none; } }
@keyframes drawer-fade { from { opacity: 0; } }
@media (prefers-reduced-motion: reduce) { .nav-drawer, .nav-drawer-scrim { animation: none; } }
[data-theme=dark] #app .menu-button { background: #111; border-color: #333; }
[data-theme=dark] #app .menu-button:is(:hover,[aria-expanded="true"]) { background: #1c1c1c; border-color: #555; }
[data-theme=dark] #app .nav-drawer { background: #0b0b0b; border-color: #2c2c2c; box-shadow: 10px 0 32px #000c; }
[data-theme=dark] #app .drawer-head { background: #0b0b0b; border-color: #222; }
[data-theme=dark] #app .drawer-section { border-color: #1d1d1d; }
[data-theme=dark] #app .drawer-section h2, [data-theme=dark] #app .drawer-identity small, [data-theme=dark] #app .drawer-field { color: #9a9a9a; }
[data-theme=dark] #app .drawer-avatar { background: #171717; border-color: #333; }
[data-theme=dark] #app .drawer-link, [data-theme=dark] #app .drawer-switch { background: transparent; color: #e5e5e5; }
[data-theme=dark] #app :is(.drawer-link, .drawer-switch):hover { background: #1a1a1a; }
[data-theme=dark] #app .drawer-link[aria-current="page"] { background: #1f1f1f; box-shadow: inset 3px 0 0 #a3a3a3; }
[data-theme=dark] #app .drawer-switch i { background: #3a3a3a; }
[data-theme=dark] #app .drawer-switch[aria-checked="true"] i { background: #4f9e7f; }
</style>
