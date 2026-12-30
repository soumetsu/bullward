<script setup>
import { computed } from 'vue'
import { AUTOMATION_SHORT, automationCountLabel, automationLabel } from '../accounts.js'

// `strong`: a filled pill that names the state (the portfolio switcher's face); the default stays a small dot + AUTO.
const props = defineProps({ automation: Object, counts: Object, dotOnly: Boolean, strong: Boolean })
const state = computed(() => props.automation?.state ?? (props.counts?.total ? 'group' : ''))
const label = computed(() => props.automation ? automationLabel(props.automation) : automationCountLabel(props.counts))
</script>

<template>
  <span v-if="state" class="portfolio-auto-badge" :class="{ strong }" :data-state="state" :title="label"
        :aria-label="label" role="img" data-testid="automation-badge">
    <i v-if="automation" aria-hidden="true"></i>
    <span v-if="!dotOnly" aria-hidden="true">{{ counts ? counts.total + ' auto' : strong ? 'AUTO · ' + AUTOMATION_SHORT[state] : 'AUTO' }}</span>
  </span>
</template>

<style>
#app .portfolio-auto-badge {
  --auto-color: #52606d;
  display:inline-flex; gap:.3em; align-items:center; flex:none; color:var(--auto-color);
  font:650 .67rem/1 var(--term-mono, monospace); white-space:nowrap; vertical-align:middle;
}
#app .portfolio-auto-badge > span { color:inherit; }
#app .portfolio-auto-badge[data-state=running] { --auto-color:#18714b; }
#app .portfolio-auto-badge[data-state=paused] { --auto-color:#895309; }
#app .portfolio-auto-badge i {
  display:inline-block; width:6px; height:6px; border:1px solid var(--auto-color); box-sizing:border-box;
  border-radius:50%; background:var(--auto-color);
}
#app .portfolio-auto-badge[data-state=waiting_open] i { background:transparent; }
#app .portfolio-auto-badge.strong {
  --auto-bg: #eef2f6;
  padding:.28em .5em; border:1px solid var(--auto-color); border-radius:999px; background:var(--auto-bg); font-size:.68rem;
}
#app .portfolio-auto-badge.strong[data-state=running] { --auto-bg:#e3f4ea; }
#app .portfolio-auto-badge.strong[data-state=waiting_open] { --auto-color:#285f8f; --auto-bg:#e7f0f8; }
#app .portfolio-auto-badge.strong[data-state=paused] { --auto-bg:#fbefd9; }
#app .portfolio-auto-badge.strong[data-state=group] { --auto-color:#18714b; --auto-bg:#e3f4ea; }
#app .portfolio-auto-badge.strong[data-state=running] i { animation: auto-pulse 1.6s ease-in-out infinite; }
@keyframes auto-pulse { 50% { opacity:.35; } }
@media (prefers-reduced-motion: reduce) { #app .portfolio-auto-badge.strong i { animation:none; } }
[data-theme=dark] #app .portfolio-auto-badge { --auto-color:#aeb9c2; color:var(--auto-color); }
[data-theme=dark] #app .portfolio-auto-badge.strong { --auto-bg:rgba(174,185,194,.12); }
[data-theme=dark] #app .portfolio-auto-badge.strong[data-state=running] { --auto-bg:rgba(107,218,173,.14); }
[data-theme=dark] #app .portfolio-auto-badge.strong[data-state=waiting_open] { --auto-color:#8fc1ec; --auto-bg:rgba(143,193,236,.14); }
[data-theme=dark] #app .portfolio-auto-badge.strong[data-state=paused] { --auto-bg:rgba(237,186,100,.14); }
[data-theme=dark] #app .portfolio-auto-badge.strong[data-state=group] { --auto-color:#6bdaad; --auto-bg:rgba(107,218,173,.14); }
[data-theme=dark] #app .portfolio-auto-badge[data-state=running] { --auto-color:#6bdaad; }
[data-theme=dark] #app .portfolio-auto-badge[data-state=paused] { --auto-color:#edba64; }
</style>
