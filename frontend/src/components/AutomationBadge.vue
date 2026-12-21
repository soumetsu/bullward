<script setup>
import { computed } from 'vue'
import { automationCountLabel, automationLabel } from '../accounts.js'

const props = defineProps({ automation: Object, counts: Object, dotOnly: Boolean })
const state = computed(() => props.automation?.state ?? (props.counts?.total ? 'group' : ''))
const label = computed(() => props.automation ? automationLabel(props.automation) : automationCountLabel(props.counts))
</script>

<template>
  <span v-if="state" class="portfolio-auto-badge" :data-state="state" :title="label"
        :aria-label="label" role="img">
    <i v-if="automation" aria-hidden="true"></i>
    <span v-if="!dotOnly" aria-hidden="true">{{ counts ? counts.total + ' auto' : 'AUTO' }}</span>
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
[data-theme=dark] #app .portfolio-auto-badge { --auto-color:#aeb9c2; color:var(--auto-color); }
[data-theme=dark] #app .portfolio-auto-badge[data-state=running] { --auto-color:#6bdaad; }
[data-theme=dark] #app .portfolio-auto-badge[data-state=paused] { --auto-color:#edba64; }
</style>
