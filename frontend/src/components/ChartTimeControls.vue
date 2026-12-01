<script setup>
defineProps({
  presets: { type: Object, required: true },
  range: { type: String, required: true },
  intervals: { type: Object, required: true },
  interval: { type: String, required: true },
  intervalLocked: Boolean,
  position: { type: String, required: true },
})
defineEmits(['range', 'interval'])
</script>

<template>
  <div class="chart-time-controls" role="group" :aria-label="`Chart time controls (${position})`">
    <div class="chart-ranges" role="group" aria-label="Visible range">
      <span>Range</span>
      <button v-for="(preset, key) in presets" :key="key" type="button"
              :aria-pressed="range === key" :aria-label="preset.label"
              @click="$emit('range', key)">{{ key }}</button>
    </div>
    <slot />
    <label class="chart-interval">
      Candle interval
      <select :id="position === 'above' ? 'timeframe' : 'timeframe-below'" :value="interval"
              :disabled="intervalLocked" @change="$emit('interval', $event.target.value)">
        <option v-for="(label, value) in intervals" :key="value" :value="value">{{ label }}</option>
      </select>
    </label>
  </div>
</template>

<style scoped>
.chart-time-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 20px;
  padding: 10px 16px;
  border-block: 1px solid #dce5df;
  background: #f4f8f6;
  color: #355449;
  font-size: .8125rem;
}
.chart-ranges, .chart-interval { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.chart-ranges > span { margin-right: 3px; }
.chart-ranges button { padding: 5px 8px; min-height: 32px; min-width: 34px; }
.chart-ranges button[aria-pressed="true"] { background: #d7eadd; border-color: #84ad98; color: #174c40; }
.chart-interval select { width: auto; padding: 5px 8px; min-height: 32px; }
.chart-interval select:disabled { opacity: .6; }
</style>
