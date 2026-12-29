<script setup>
import { CHART_ENGINES, chartEngine, setChartEngine } from '../chartPreference'
</script>

<template>
  <span class="engine-switch" role="group" aria-label="Chart engine" data-testid="chart-engine-switch">
    <button v-for="(name, id) in CHART_ENGINES" :key="id" type="button" :aria-pressed="chartEngine === id"
            :title="id === 'bullward' ? 'Bullward chart: positions, orders, automation levels, drawing tools and chart trading' : 'TradingView Lightweight Charts'"
            @click="setChartEngine(id)">{{ name }}</button>
  </span>
</template>

<style scoped>
.engine-switch { display: inline-flex; border: 1px solid var(--term-border, #d5dce2); border-radius: var(--term-radius, 3px); overflow: hidden; }
.engine-switch button { padding: 3px 8px; border: 0; border-radius: 0; background: transparent; color: var(--term-text-muted, #52606d); font-size: 11px; font-weight: 600; }
.engine-switch button + button { border-left: 1px solid var(--term-border, #d5dce2); }
.engine-switch button[aria-pressed='true'] { background: var(--term-accent-soft, #eff6ff); color: var(--term-accent, #1d4ed8); }
</style>
